"use strict";
(() => {
  const config = JSON.parse(document.getElementById("auth-config").textContent);
  const $ = id => document.getElementById(id);
  const panels = [...document.querySelectorAll(".view-panel")];
  const reducedMotion = motionPreference;
  const isValidEmail = email => email.length <= 254 && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email);
  const controllers = new Set();
  let busy = false, finished = false, morph = null, expiryTimer;
  let contextRefresh = null;
  let appOpenTimer;
  let browserOnlyLogin = false, currentAccount = null;
  const historyKey = "codepulse_account_history";
  function readHistory(storage) {
    try {
      const list = JSON.parse(window[storage].getItem(historyKey) || "[]");
      return Array.isArray(list) ? list.filter(a => a && typeof a.uid === "string" && a.uid.length <= 64 &&
        typeof a.nickname === "string" && a.nickname.length <= 150 &&
        typeof a.email === "string" && a.email.length <= 254 &&
        typeof a.username === "string" && a.username.length <= 150).slice(0, 5) : [];
    } catch (_) { return []; }
  }
  function writeHistory(storage, list) {
    try { window[storage].setItem(historyKey, JSON.stringify(list.slice(0, 5))); } catch (_) { /* Private browsing can deny storage. */ }
  }
  function rememberAccount(account) {
    const profile = {uid: account.uid, nickname: account.nickname || account.username || "CodePulse",
      email: account.email || "", username: account.username || account.email || ""};
    const persistent = readHistory("localStorage").filter(a => a.uid !== profile.uid);
    const temporary = readHistory("sessionStorage").filter(a => a.uid !== profile.uid);
    if ($("remember-me").checked) persistent.unshift(profile); else temporary.unshift(profile);
    writeHistory("localStorage", persistent); writeHistory("sessionStorage", temporary);
  }
  const deadline = performance.now() + (config.expires_in || 0) * 1000;

  function clearError() {
    $("form-error").hidden = true;
    document.querySelectorAll("[aria-invalid]").forEach(input => {
      input.removeAttribute("aria-invalid"); input.removeAttribute("aria-describedby");
    });
  }

  // Keep the reference's blur/slide transition and ease the well's changing height.
  function switchMode(mode, silent = false) {
    if (busy && !silent) return;
    if (!$("view-" + mode)) return;
    if (mode !== "success" && $("account-menu").matches(":popover-open")) $("account-menu").hidePopover();
    clearError(); hideToast();
    const well = $("auth-well"), before = well.getBoundingClientRect().height;
    if (morph) morph.cancel();
    currentViewMode = mode;
    for (const panel of panels) {
      const active = panel.id === "view-" + mode;
      panel.classList.toggle("view-panel-active", active);
      panel.classList.toggle("view-panel-hidden", !active);
      panel.setAttribute("aria-hidden", String(!active));
      panel.inert = !active;
    }
    $("mode-switcher").classList.toggle("hidden", !["login", "register"].includes(mode));
    $("mode-pill").style.transform = mode === "register" ? "translateX(100%)" : "translateX(0%)";
    for (const name of ["login", "register"]) {
      const tab = $("tab-" + name), active = mode === name;
      tab.setAttribute("aria-selected", String(active)); tab.tabIndex = active ? 0 : -1;
      tab.className = "relative z-10 py-2 text-[13px] font-semibold rounded-[12px] transition-colors duration-200 cursor-pointer flex items-center justify-center gap-1.5 " +
        (active ? "text-slate-900 dark:text-white" : "text-slate-500 dark:text-zinc-400 hover:text-slate-800 dark:hover:text-zinc-200");
    }
    const after = well.getBoundingClientRect().height;
    if (!reducedMotion.matches && Math.abs(before - after) > 1) {
      morph = well.animate([{height: before + "px"}, {height: after + "px"}], {
        duration: 340, easing: "cubic-bezier(0.22, 1, 0.36, 1)"
      });
    }
  }
  window.switchMode = switchMode;

  function report(error) {
    if (error.expired) { showExpired(); return; }
    if (["expired", "logged-out"].includes(currentViewMode)) return;
    const message = error.message || "操作未完成，请重试。";
    $("form-error").textContent = message; $("form-error").hidden = false;
    showToast(message, "error");
    const field = $(error.field);
    if (field) {
      field.setAttribute("aria-invalid", "true"); field.setAttribute("aria-describedby", "form-error");
      if (!field.disabled) field.focus();
    }
    triggerShake("auth-card");
  }
  function invalid(message, field) { report({message, field}); return false; }

  async function api(action, data = {}, minDuration = 0) {
    const controller = new AbortController(), started = performance.now();
    controllers.add(controller);
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      let response, payload;
      for (let attempt = 0; attempt < 2; attempt++) {
        response = await fetch(`/sso/api/${action}`, {
          method: "POST", credentials: "same-origin", signal: controller.signal,
          headers: {"Content-Type": "application/json", "X-CSRF-Token": config.csrf || ""},
          body: JSON.stringify({...data, state: config.state})
        });
        payload = await response.json();
        if (attempt || response.status !== 403 || !payload.data?.csrf_refresh_required) break;
        // A rejected CSRF request has no side effects. Refresh just once and retain inputs.
        if (!contextRefresh) {
          contextRefresh = (async () => {
            const refresh = await fetch(`/sso/session?state=${encodeURIComponent(config.state)}`, {
              credentials: "same-origin", cache: "no-store", signal: controller.signal
            });
            const context = await refresh.json();
            if (!refresh.ok || context.code !== 0) {
              throw Object.assign(new Error(context.msg || "无法同步登录状态。"), context.data || {});
            }
            config.csrf = context.data.csrf;
          })().finally(() => { contextRefresh = null; });
        }
        await contextRefresh;
      }
      if (!response.ok || payload.code !== 0) {
        const error = new Error(payload.msg || "请求未完成，请重试。");
        Object.assign(error, payload.data || {}); throw error;
      }
      if (payload.data.csrf) config.csrf = payload.data.csrf;
      const remaining = minDuration - (performance.now() - started);
      if (remaining > 0 && !reducedMotion.matches) await new Promise(resolve => setTimeout(resolve, remaining));
      return payload.data;
    } catch (error) {
      if (error instanceof TypeError || error.name === "AbortError" || error instanceof SyntaxError) {
        throw new Error("暂时无法连接登录服务，请检查连接后重试。");
      }
      throw error;
    } finally { clearTimeout(timer); controllers.delete(controller); }
  }

  async function submitting(form, prefix, label, action) {
    if (busy) return;
    busy = true; clearError(); hideToast(); flareLaserBorder();
    const controls = [...form.querySelectorAll("input,button"), $("tab-login"), $("tab-register")];
    const states = controls.map(control => control.disabled);
    const text = $(prefix + "-btn-text"), spinner = $(prefix + "-btn-spinner"), original = text.textContent;
    controls.forEach(control => { control.disabled = true; });
    text.textContent = label; spinner.classList.remove("hidden"); form.setAttribute("aria-busy", "true");
    document.documentElement.dataset.submitting = "1";
    try { await action(); } catch (error) { report(error); }
    finally {
      delete document.documentElement.dataset.submitting;
      busy = false;
      controls.forEach((control, index) => { control.disabled = states[index]; });
      text.textContent = original; spinner.classList.add("hidden"); form.removeAttribute("aria-busy");
        const field = form.querySelector('[aria-invalid="true"]');
      if (!form.inert && field) field.focus();
    }
  }

  function showExpired() {
    finished = true; clearTimeout(expiryTimer); switchMode("expired", true);
  }
  function clearPassword(id) {
    const input = $(id), button = document.querySelector(`[data-password="${id}"]`);
    input.value = ""; input.type = "password";
    button.setAttribute("aria-pressed", "false"); button.setAttribute("aria-label", "显示密码");
    button.querySelector(".eye-open").classList.remove("hidden");
    button.querySelector(".eye-closed").classList.add("hidden");
  }
  function showSuccess(account, quiet = false, desktopPending = false) {
    finished = true; clearTimeout(expiryTimer);
    currentAccount = account;
    browserOnlyLogin = true;
    rememberAccount(account);
    const name = account.nickname || account.username || "CodePulse";
    $("logged-avatar-badge").textContent = [...name].slice(0, 2).join("").toUpperCase();
    showAvatar($("logged-avatar-badge"), account.avatar_url);
    $("logged-user-display").textContent = name; $("logged-user-display").title = name;
    $("logged-email-display").textContent = account.email || "个人账号";
    $("logged-email-display").title = account.email || "个人账号";
    $("logged-session-badge").textContent = $("remember-me").checked ? "已保持登录" : "当前会话";
    $("account-picker").setAttribute("aria-label", "选择账号，当前 " + name);
    $("enter-app").href = desktopPending ? "codepulse://connect" : "codepulse://open";
    renderAccountMenu();
    ["login-password", "reg-password"].forEach(clearPassword);
    switchMode("success", true);
    if (!quiet) { flareLaserBorder(); }
  }
  function chooseAccounts(accounts) {
    const options = $("account-options"); options.replaceChildren();
    accounts.forEach((account, index) => {
      const label = document.createElement("label"); label.className = "account-option";
      const radio = document.createElement("input"); radio.type = "radio"; radio.name = "identity";
      radio.value = account.key; radio.checked = index === 0;
      const content = document.createElement("span"), title = document.createElement("strong"), note = document.createElement("small");
      title.textContent = account.nickname; note.textContent = account.enterprise_name || "个人账号";
      content.append(title, note); label.append(radio, content); options.append(label);
    });
    switchMode("accounts", true);
  }
  function completeLogin(data) { if (data.approved) showSuccess(data.account, false, !!data.desktop_pending); else chooseAccounts(data.identities); }

  function autofillLogin(username, message) {
    switchMode("login", true);
    $("login-username").value = username; clearPassword("login-password");
    handleLoginAccountInput(username);
    const wrap = $("login-user-wrap"); wrap.classList.remove("animate-emerald-autofill");
    void wrap.offsetWidth; wrap.classList.add("animate-emerald-autofill");
    showToast(message, "success");
    setTimeout(() => { if (currentViewMode === "login") $("login-password").focus(); }, reducedMotion.matches ? 0 : 280);
  }
  $("view-register").addEventListener("submit", event => {
    event.preventDefault();
    const username = $("reg-username").value.trim(), email = $("reg-email").value.trim();
    const password = $("reg-password").value;
    if (!validateRegUsername(username)) return invalid("请输入 2–20 位中文、字母、数字或下划线用户名。", "reg-username");
    if (!isValidEmail(email)) return invalid("请输入有效的邮箱地址。", "reg-email");
    if (password.length < 8 || password.length > 128) return invalid("密码需为 8–128 个字符。", "reg-password");
    submitting(event.currentTarget, "reg", "创建中", async () => {
      const data = await api("register", {username, email, password}, 360);
      $("view-register").reset(); clearPassword("reg-password"); validateRegUsername(""); $("reg-email-wrap").classList.remove("slot-valid"); updatePasswordStrength("", "strength-bar");
      autofillLogin(data.username, "注册成功 · 请登录");
    });
  });
  $("view-login").addEventListener("submit", event => {
    event.preventDefault();
    const username = $("login-username").value.trim(), password = $("login-password").value;
    if (!username) return invalid("请输入用户名或邮箱。", "login-username");
    if (!password) return invalid("请输入登录密码。", "login-password");
    submitting(event.currentTarget, "login", "验证中", async () => {
      const data = await api(browserOnlyLogin ? "browser-login" : "login", {username, password, remember: $("remember-me").checked}, 360);
      $("login-password").value = ""; completeLogin(data);
    });
  });
  $("account-choice").addEventListener("submit", async event => {
    event.preventDefault(); if (busy) return;
    const selected = document.querySelector("#account-options input:checked");
    if (!selected) return report(new Error("请选择登录身份。"));
    busy = true; const button = event.currentTarget.querySelector("button");
    const controls = [...$("view-accounts").querySelectorAll("input,button")];
    const states = controls.map(control => control.disabled);
    controls.forEach(control => { control.disabled = true; });
    const original = button.textContent; button.textContent = "授权中";
    try { showSuccess((await api("authorize", {identity_key: selected.value}, 360)).account); }
    catch (error) { report(error); }
    finally {
      busy = false; controls.forEach((control, index) => { control.disabled = states[index]; });
      button.textContent = original;
    }
  });
  $("browser-logout").addEventListener("click", async () => {
    if (busy) return;
    busy = true; $("browser-logout").disabled = true;
    try { await api("logout"); switchMode("logged-out", true); }
    catch (error) { report(error); }
    finally { busy = false; $("browser-logout").disabled = false; }
  });

  // A direct user-initiated link lets the browser hand foreground activation to
  // the installed app. No login credentials or ticket secrets enter the URI.
  const enterApp = $("enter-app");
  function resetAppButton() {
    clearTimeout(appOpenTimer);
    enterApp.removeAttribute("aria-disabled");
    enterApp.removeAttribute("aria-busy");
    enterApp.setAttribute("aria-label", "进入 CodePulse 软件");
  }
  enterApp.addEventListener("click", event => {
    if (enterApp.getAttribute("aria-disabled") === "true") { event.preventDefault(); return; }
    enterApp.setAttribute("aria-disabled", "true");
    enterApp.setAttribute("aria-busy", "true");
    enterApp.setAttribute("aria-label", "正在打开 CodePulse");
    appOpenTimer = setTimeout(resetAppButton, 1800);
  });
  window.addEventListener("focus", resetAppButton);

  const accountMenu = $("account-menu"), accountPicker = $("account-picker");
  function closeAccountMenu(focus = false) {
    if (accountMenu.matches(":popover-open")) accountMenu.hidePopover();
    if (focus) accountPicker.focus();
  }
  function useAnotherAccount(account, mode = "login") {
    if (busy) return;
    closeAccountMenu();
    // Pending desktop authorization must keep using /login and its original
    // ticket. Only an already approved page switches the browser separately.
    browserOnlyLogin = finished;
    switchMode(mode, true);
    $("login-username").value = account ? account.email || account.username : "";
    handleLoginAccountInput($("login-username").value);
    clearPassword("login-password");
    clearPassword("reg-password"); updatePasswordStrength("", "strength-bar");
    const field = mode === "register" ? $("reg-username") : account ? $("login-password") : $("login-username");
    field.focus();
    // Native popover dismissal can restore its invoker's focus after this
    // handler. Settle the form transition without stealing a user's new focus.
    const settleFocus = () => {
      if (currentViewMode === mode && !document.activeElement.closest("#view-" + mode)) field.focus({preventScroll: true});
    };
    requestAnimationFrame(settleFocus);
    // Wait for the actual panel transition rather than guessing its duration.
    // An input in a still-hidden panel can reject the initial focus request.
    const transitions = $("view-" + mode).getAnimations().map(animation => animation.finished);
    if (morph) transitions.push(morph.finished);
    Promise.allSettled(transitions).then(settleFocus);
  }
  $("choose-other-account").addEventListener("click", () => useAnotherAccount(null));
  $("choose-register-account").addEventListener("click", () => useAnotherAccount(null, "register"));
  function renderAccountMenu() {
    if (!currentAccount) return;
    const seen = new Set(), profiles = [currentAccount, ...readHistory("sessionStorage"), ...readHistory("localStorage")]
      .filter(a => a.uid && !seen.has(a.uid) && seen.add(a.uid)).slice(0, 5);
    accountMenu.replaceChildren();
    profiles.forEach(account => {
      const selected = account.uid === currentAccount.uid;
      const option = document.createElement("button"); option.type = "button"; option.className = "account-menu-option";
      option.setAttribute("role", "option"); option.setAttribute("aria-selected", String(selected));
      option.tabIndex = selected ? 0 : -1;
      const avatar = document.createElement("span"), details = document.createElement("span");
      const name = document.createElement("span"), email = document.createElement("span");
      avatar.className = "account-menu-avatar"; avatar.textContent = [...(account.nickname || account.username || "CP")].slice(0, 2).join("").toUpperCase();
      showAvatar(avatar, account.avatar_url);
      details.className = "account-menu-details"; name.className = "account-menu-name"; email.className = "account-menu-email";
      name.textContent = account.nickname || account.username || "CodePulse"; email.textContent = account.email || account.username || "个人账号";
      name.title = name.textContent; email.title = email.textContent; details.append(name, email); option.append(avatar, details);
      if (selected) {
        const check = document.createElementNS("http://www.w3.org/2000/svg", "svg"); check.setAttribute("class", "account-menu-check"); check.setAttribute("viewBox", "0 0 24 24"); check.setAttribute("aria-hidden", "true");
        const path = document.createElementNS("http://www.w3.org/2000/svg", "path"); path.setAttribute("d", "m5 12 4 4L19 6"); path.setAttribute("fill", "none"); path.setAttribute("stroke", "currentColor"); path.setAttribute("stroke-width", "2"); path.setAttribute("stroke-linecap", "round"); path.setAttribute("stroke-linejoin", "round"); check.append(path); option.append(check);
      }
      option.addEventListener("click", () => selected ? closeAccountMenu(true) : useAnotherAccount(account));
      accountMenu.append(option);
    });
    const add = document.createElement("button"); add.type = "button"; add.className = "account-menu-add";
    add.textContent = "+ 使用其他账号"; add.addEventListener("click", () => useAnotherAccount(null)); accountMenu.append(add);
  }
  function showAvatar(element, value) {
    if (typeof value !== "string" || value.length > 4 * 1024 * 1024 || !/^data:image\/png;base64,[A-Za-z0-9+/=]+$/.test(value)) return;
    const image = document.createElement("img"); image.src = value; image.alt = "";
    image.className = "profile-avatar-image"; image.draggable = false;
    element.replaceChildren(image);
  }
  function positionAccountMenu(opening = false) {
    if (!opening && !accountMenu.matches(":popover-open")) return;
    const box = document.querySelector(".session-pass").getBoundingClientRect(), edge = 12;
    const width = Math.min(Math.max(240, box.width), innerWidth - 2 * edge);
    const height = accountMenu.offsetHeight || Math.min(280, accountMenu.children.length * 60);
    accountMenu.style.width = width + "px";
    accountMenu.style.left = Math.max(edge, Math.min(box.left, innerWidth - width - edge)) + "px";
    const below = box.bottom + 7, above = box.top - height - 7;
    accountMenu.style.top = Math.max(edge, Math.min(below + height <= innerHeight - edge ? below : above, innerHeight - height - edge)) + "px";
  }
  accountMenu.addEventListener("beforetoggle", event => { if (event.newState === "open") positionAccountMenu(true); });
  accountMenu.addEventListener("toggle", event => {
    const open = event.newState === "open";
    accountPicker.setAttribute("aria-expanded", String(open));
    if (open) {
      positionAccountMenu();
      if (!accountMenu.contains(document.activeElement)) accountMenu.querySelector('[aria-selected="true"]')?.focus({preventScroll: true});
    }
  });
  accountPicker.addEventListener("keydown", event => {
    if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
    event.preventDefault(); accountMenu.showPopover();
    const options = [...accountMenu.querySelectorAll("button")];
    options[event.key === "ArrowUp" ? options.length - 1 : 0]?.focus({preventScroll: true});
  });
  accountMenu.addEventListener("keydown", event => {
    if (event.key === "Escape") { event.preventDefault(); closeAccountMenu(true); return; }
    if (event.key === "Tab") { closeAccountMenu(true); return; }
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
    event.preventDefault(); const options = [...accountMenu.querySelectorAll("button")], index = options.indexOf(document.activeElement);
    const next = event.key === "Home" ? 0 : event.key === "End" ? options.length - 1 : (index + (event.key === "ArrowDown" ? 1 : -1) + options.length) % options.length;
    options[next]?.focus({preventScroll: true});
  });
  window.addEventListener("resize", () => positionAccountMenu());
  window.addEventListener("scroll", () => positionAccountMenu(), true);

  document.querySelectorAll("[data-mode]").forEach(button => button.addEventListener("click", () => switchMode(button.dataset.mode)));
  for (const [index, name] of ["login", "register"].entries()) $("tab-" + name).addEventListener("keydown", event => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key) || busy) return;
    event.preventDefault(); const next = event.key === "Home" ? "login" : event.key === "End" ? "register" : index ? "login" : "register";
    switchMode(next); $("tab-" + next).focus();
  });
  for (const name of ["light", "dark"]) $("theme-btn-" + name).addEventListener("click", () => setTheme(name));
  $("remember-me").title = "保持浏览器登录，客户端登录由 CodePulse 管理";
  document.querySelectorAll("[data-password]").forEach(button => {
    button.tabIndex = 0;
    button.addEventListener("click", () => {
      togglePasswordVisibility(button.dataset.password, button);
      const reveal = $(button.dataset.password).type === "text";
      button.setAttribute("aria-pressed", String(reveal)); button.setAttribute("aria-label", reveal ? "隐藏密码" : "显示密码");
    });
  });
  $("login-user-clear").addEventListener("click", () => { clearInput("login-username"); handleLoginAccountInput(""); });
  $("reg-user-clear").addEventListener("click", () => { clearInput("reg-username"); validateRegUsername(""); });
  $("login-username").addEventListener("input", () => { handleLoginAccountInput($("login-username").value); hideToast(); });
  $("reg-username").addEventListener("input", () => validateRegUsername($("reg-username").value));
  $("reg-email").addEventListener("input", () => {
    $("reg-email-wrap").classList.toggle("slot-valid", isValidEmail($("reg-email").value.trim()));
  });
  $("reg-password").addEventListener("input", () => updatePasswordStrength($("reg-password").value, "strength-bar"));
  document.querySelectorAll("input").forEach(input => input.addEventListener("input", () => {
    input.removeAttribute("aria-invalid"); input.removeAttribute("aria-describedby");
  }));
  document.querySelectorAll(".close-page").forEach(button => button.addEventListener("click", () => {
    window.close(); showToast("请切回 CodePulse 客户端继续使用。", "success");
  }));

  if (typeof config.remember === "boolean") $("remember-me").checked = config.remember;
  if (config.status === "expired") showExpired();
  else if (config.status === "approved") showSuccess(config.account, true, !!config.desktop_pending);
  else {
    switchMode("login", true);
    if (config.identities && config.identities.length) {
      if (config.can_continue === true && new URLSearchParams(location.search).get("continue") === "1" && config.identities.length === 1) {
        busy = true;
        api("authorize", {identity_key: config.identities[0].key}).then(completeLogin).catch(report).finally(() => { busy = false; });
      } else chooseAccounts(config.identities);
    }
    expiryTimer = setTimeout(showExpired, Math.max(0, deadline - performance.now()));
  }
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !finished && performance.now() >= deadline) showExpired();
  });
  window.addEventListener("pagehide", () => {
    clearTimeout(expiryTimer); clearTimeout(appOpenTimer); controllers.forEach(controller => controller.abort());
  });
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
})();
