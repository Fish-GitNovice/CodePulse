"""用真实 Chromium 验证网页交互、桌面回传和离线资源。"""

from pathlib import Path
from queue import Queue
import re
from threading import Thread

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

from codepulse.account import AccountStore, AuthConfig, ExternalLinkAuthProvider
from codepulse.account.server import AuthServer, Identity

EMAIL = "browser@example.com"
PASSWORD = "Browser_password_2026"


@pytest.fixture(scope="module")
def chromium():
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("需要本机 Playwright Chromium")
        browser = playwright.chromium.launch(headless=True, args=[
            "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
        yield browser
        browser.close()


def authorize_url(server):
    with httpx.Client(trust_env=False) as client:
        response = client.post(f"{server.base_url}/v2/plugin/auth/state").json()
        return response["data"]["auth_url"]


def test_success_card_long_identity_and_return_link(chromium):
    with AuthServer() as server:
        state = server.state.new_state()
        email = "a-very-long-email-address-for-the-success-layout@example.com"
        server.state.approve(state, Identity(uid="layout-only", nickname="二十个字符的名字用于测试登录成功布局显示", email=email))
        context = chromium.new_context(viewport={"width": 1000, "height": 900})
        page = context.new_page()
        try:
            page.goto(f"{server.base_url}/sso/authorize?state={state}")
            expect(page.locator("#view-success")).to_be_visible()
            for width in [1000, 570, 420, 375, 320]:
                page.set_viewport_size({"width": width, "height": 900})
                for theme in ["light", "dark"]:
                    page.locator("#theme-btn-" + theme).click()
                    page.mouse.move(0, 890)
                    # Settle pointer tilt before comparing untransformed rectangles.
                    page.wait_for_function("() => tiltX === 0 && tiltY === 0")
                    layout = page.evaluate("""() => {
                      const badge = document.querySelector('#logged-session-badge');
                      const text = document.createRange(); text.selectNodeContents(badge);
                      const card = document.querySelector('.session-pass').getBoundingClientRect();
                      const email = document.querySelector('#logged-email-display');
                      const link = document.querySelector('#enter-app').getBoundingClientRect();
                      return {lines:text.getClientRects().length, badgeWidth:badge.clientWidth,
                        badgeTextWidth:badge.scrollWidth, emailWidth:email.clientWidth, emailTextWidth:email.scrollWidth,
                        inside:link.left >= card.left && link.right <= card.right && link.bottom <= card.bottom,
                        overflow:document.documentElement.scrollWidth > innerWidth};
                    }""")
                    assert layout["lines"] == 1, (width, theme, layout)
                    assert layout["badgeWidth"] >= layout["badgeTextWidth"], (width, theme, layout)
                    assert layout["emailWidth"] < layout["emailTextWidth"]
                    assert layout["inside"] and not layout["overflow"], (width, theme, layout)
                    page.locator("#account-picker").click()
                    expect(page.locator("#account-menu")).to_be_visible()
                    menu = page.locator("#account-menu").bounding_box()
                    assert menu["x"] >= 0 and menu["x"] + menu["width"] <= width
                    page.keyboard.press("Escape")
                    expect(page.locator("#account-picker")).to_have_attribute("aria-expanded", "false")
                    expect(page.locator("#account-picker")).to_be_focused()
            expect(page.locator("#enter-app")).to_have_attribute("href", "codepulse://open")
            # Avoid launching a real app from a headless regression test, but let
            # the production listener run and check its retry/fallback state.
            page.evaluate("document.querySelector('#enter-app').addEventListener('click', e => e.preventDefault())")
            page.locator("#enter-app").focus()
            page.keyboard.press("Enter")
            expect(page.locator("#enter-app")).to_have_text("")
            assert page.locator("#enter-app-help").count() == 0
            expect(page.locator("#enter-app")).to_have_attribute("aria-label", "正在打开 CodePulse")
            expect(page.locator("#enter-app")).to_have_attribute("aria-busy", "true")
            page.locator("#enter-app").dispatch_event("click")
            expect(page.locator("#enter-app")).to_have_attribute("aria-label", "进入 CodePulse 软件", timeout=4000)
            assert page.locator("#enter-app").get_attribute("aria-disabled") is None
        finally:
            context.close()


def test_browser_account_dropdown_reauthenticates_and_hands_off_to_the_app(tmp_path, chromium):
    from codepulse.account.server import write_client_config
    from codepulse.desktop.shell.desktop_protocol import connect_browser_account

    with AuthServer(users_path=tmp_path / "users.sqlite3") as server:
        first = server.directory.create("first@example.com", PASSWORD, username="first_user")
        second = server.directory.create("second@example.com", PASSWORD, username="second_user")
        root = tmp_path / "desktop"
        write_client_config(server.base_url, config_dir=root / "account")
        context = chromium.new_context(viewport={"width": 1000, "height": 900})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        provider = ExternalLinkAuthProvider(AuthConfig(endpoint=server.base_url, timeout=20, interval=.05))
        store = AccountStore(root, provider=provider)
        try:
            def opener(url):
                page.goto(url)
                page.locator("#login-username").fill("first@example.com")
                page.locator("#login-password").fill(PASSWORD)
                page.locator("#login-submit-btn").click()
                expect(page.locator("#view-success")).to_be_visible()
                return True
            provider._opener = opener
            original = store.auth.login()
            original_state = page.url.split("state=")[1]
            assert original.account.uid == first["uid"]
            page.locator("#account-picker").click()
            expect(page.locator("#account-picker")).to_have_attribute("aria-expanded", "true")
            expect(page.locator('#account-menu [aria-selected="true"]')).to_contain_text("first_user")
            page.locator("#account-menu .account-menu-add").click()
            expect(page.locator("#view-login")).to_be_visible()
            page.locator("#login-username").fill("second@example.com")
            page.locator("#login-password").fill(PASSWORD)
            page.locator("#login-submit-btn").click()
            expect(page.locator("#logged-user-display")).to_have_text("second_user")
            expect(page.locator("#enter-app")).to_have_attribute("href", "codepulse://connect")
            assert server.state.state_of(original_state).identity.uid == first["uid"]
            assert store.storage.load().account.uid == first["uid"]
            page.reload()
            expect(page.locator("#logged-user-display")).to_have_text("second_user")

            def continuation(url):
                target = context.new_page()
                target.goto(url)
                expect(target.locator("#view-success")).to_be_visible()
                expect(target.locator("#logged-user-display")).to_have_text("second_user")
                target.close()
                return True
            assert connect_browser_account(root=root, opener=continuation)
            switched = store.storage.load()
            assert switched.account.uid == second["uid"]
            raw = store.storage.path.read_text(encoding="utf-8")
            assert switched.auth.access_token not in raw and PASSWORD not in raw
            assert switched.auth.access_token != original.auth.access_token
            page.locator("#account-picker").click()
            expect(page.locator('#account-menu [aria-selected="true"]')).to_contain_text("second_user")
            assert page.locator('#account-menu [role="option"]').count() == 2
            page.locator('#account-menu [role="option"]').filter(has_text="first_user").click()
            expect(page.locator("#login-username")).to_have_value("first@example.com")
            expect(page.locator("#login-password")).to_have_value("")
            expect(page.locator("#login-password")).to_be_focused()
            page.locator("#login-password").fill("incorrect")
            page.locator("#login-submit-btn").click()
            expect(page.locator("#form-error")).to_have_text("账号或密码错误。")
            assert store.storage.load().account.uid == second["uid"]
            history = page.evaluate("JSON.parse(localStorage.getItem('codepulse_account_history'))")
            assert {item["uid"] for item in history} == {first["uid"], second["uid"]}
            assert all(set(item) == {"uid", "nickname", "email", "username"} for item in history)
            assert PASSWORD not in page.evaluate("JSON.stringify(localStorage)")
            assert not errors, errors
        finally:
            store.close()
            context.close()


def test_registration_browser_login_reaches_desktop_and_persists(tmp_path, chromium):
    with AuthServer(users_path=tmp_path / "users.sqlite3") as server:
        opened, results = Queue(), Queue()

        def opener(url):
            opened.put(url)
            return True

        provider = ExternalLinkAuthProvider(
            AuthConfig(endpoint=server.base_url, interval=0.1, timeout=60), opener=opener)
        store = AccountStore(tmp_path / "desktop", provider=provider)

        def login():
            try:
                results.put(store.auth.login())
            except Exception as exc:
                results.put(exc)

        thread = Thread(target=login, daemon=True)
        context = chromium.new_context(color_scheme="light")
        page = context.new_page()
        errors, hosts = [], set()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: hosts.add(request.url.split("/")[2]))
        thread.start()
        try:
            page.goto(opened.get(timeout=5))
            expect(page.locator("#view-login")).to_be_visible()
            assert page.locator("input[type=tel], [id*=otp], #send-code-btn").count() == 0
            page.locator("#login-username").fill(EMAIL)
            page.locator("#login-password").fill("incorrect")
            page.locator("#login-submit-btn").click()
            expect(page.locator("#form-error")).to_have_text("账号或密码错误。")
            assert results.empty()

            page.locator("#tab-register").click()
            page.locator("#reg-username").fill("测试用户2026")
            page.locator("#reg-email").fill(EMAIL)
            page.locator("#reg-password").fill(PASSWORD)
            page.locator('[data-password="reg-password"]').click()
            expect(page.locator("#reg-password")).to_have_attribute("type", "text")
            page.locator("#reg-submit-btn").click()
            expect(page.locator("#view-login")).to_be_visible()
            expect(page.locator("#login-username")).to_have_value("测试用户2026")
            expect(page.locator("#reg-password")).to_have_value("")
            page.locator("#login-password").fill(PASSWORD)
            page.locator("#login-password").press("Enter")
            expect(page.locator("#view-success")).to_be_visible()
            expect(page.locator("#toast-container")).to_be_hidden()
            expect(page.locator("#logged-user-display")).to_have_text("测试用户2026")
            session = results.get(timeout=5)
            assert not isinstance(session, Exception), session
            assert session.account.email == EMAIL
            assert store.current().uid == session.account.uid
            encrypted = store.storage.path.read_text(encoding="utf-8")
            assert PASSWORD not in encrypted and session.auth.access_token not in encrypted
            assert store.storage.load().account.uid == session.account.uid
            old_token = session.auth.access_token
            renewed = store.auth.refresh_session(force=True)
            assert renewed.auth.access_token != old_token
            assert renewed.account.uid == session.account.uid

            page.locator("#browser-logout").click()
            expect(page.locator("#view-logged-out")).to_be_visible()
            assert store.current().uid == session.account.uid
            assert set(page.evaluate("Object.keys(localStorage)")) <= {"codepulse_theme", "codepulse_account_history"}
            assert hosts == {server.base_url.split("/")[2]}
            assert not errors
        finally:
            store.auth.cancel_login()
            thread.join(timeout=5)
            store.close()
            context.close()


@pytest.mark.parametrize("entry", ["login", "register"])
def test_identity_choice_can_change_account_and_complete_pending_desktop_login(tmp_path, chromium, entry):
    with AuthServer(users_path=tmp_path / "users.sqlite3") as server:
        previous = server.directory.create("previous@example.com", PASSWORD, username="previous_user")
        if entry == "login":
            server.directory.create(EMAIL, PASSWORD, username="next_user")
        context = chromium.new_context(viewport={"width": 1000, "height": 900})
        page = context.new_page()
        errors, requests = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: requests.append(request.url) if "/sso/api/" in request.url else None)
        opened, results = Queue(), Queue()
        provider = ExternalLinkAuthProvider(
            AuthConfig(endpoint=server.base_url, interval=.05, timeout=60),
            opener=lambda url: (opened.put(url), True)[1])
        store = AccountStore(tmp_path / "desktop", provider=provider)

        def login():
            try:
                results.put(store.auth.login())
            except Exception as exc:
                results.put(exc)

        thread = Thread(target=login, daemon=True)
        try:
            # An existing browser session is what opens the identity chooser
            # instead of the login form on the next desktop login attempt.
            page.goto(authorize_url(server))
            page.locator("#login-username").fill("previous@example.com")
            page.locator("#login-password").fill(PASSWORD)
            page.locator("#login-submit-btn").click()
            expect(page.locator("#view-success")).to_be_visible()
            thread.start()
            page.goto(opened.get(timeout=5))
            state = page.url.split("state=")[1]
            expect(page.locator("#view-accounts")).to_be_visible()
            expect(page.locator("#account-options")).to_contain_text("previous_user")
            for width in (1000, 320):
                page.set_viewport_size({"width": width, "height": 900})
                for theme in ("light", "dark"):
                    page.locator("#theme-btn-" + theme).click()
                    for selector in ("#choose-other-account", "#choose-register-account"):
                        expect(page.locator(selector)).to_be_visible()
                        expect(page.locator(selector)).to_be_enabled()
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            requests.clear()
            button = "choose-other-account" if entry == "login" else "choose-register-account"
            page.locator("#" + button).focus()
            page.keyboard.press("Enter")
            expect(page.locator("#view-" + entry)).to_be_visible()
            expect(page.locator("#reg-username" if entry == "register" else "#login-username")).to_be_focused()
            assert not requests  # Opening a form neither logs out nor authorizes the old identity.
            assert server.state.state_of(state).identity is None
            assert results.empty()
            if entry == "register":
                page.locator("#reg-username").fill("next_user")
                page.locator("#reg-email").fill(EMAIL)
                page.locator("#reg-password").fill(PASSWORD)
                page.locator("#reg-submit-btn").click()
                expect(page.locator("#view-login")).to_be_visible()
                expect(page.locator("#login-username")).to_have_value("next_user")
                expect(page.locator("#reg-password")).to_be_empty()
                assert server.state.state_of(state).identity is None
            else:
                expect(page.locator("#login-username")).to_be_empty()
                page.locator("#login-username").fill(EMAIL)
            page.locator("#login-password").fill("incorrect")
            page.locator("#login-submit-btn").click()
            expect(page.locator("#form-error")).to_have_text("账号或密码错误。")
            assert server.state.state_of(state).identity is None
            assert results.empty()
            page.locator("#login-password").fill(PASSWORD)
            page.locator("#login-submit-btn").click()
            expect(page.locator("#view-success")).to_be_visible()
            expect(page.locator("#logged-user-display")).to_have_text("next_user")
            expect(page.locator("#enter-app")).to_have_attribute("href", "codepulse://open")
            session = results.get(timeout=5)
            assert not isinstance(session, Exception), session
            assert session.account.email == EMAIL and session.account.uid != previous["uid"]
            assert server.state.state_of(state).identity.uid == session.account.uid
            assert store.storage.load().account.uid == session.account.uid
            assert not any(url.endswith("/browser-login") for url in requests)
            assert not errors, errors
        finally:
            store.auth.cancel_login()
            if thread.ident is not None:
                thread.join(timeout=5)
            store.close()
            context.close()


def test_theme_keyboard_mobile_and_expired_page(tmp_path, chromium):
    with AuthServer() as server:
        context = chromium.new_context(viewport={"width": 375, "height": 812}, color_scheme="light")
        page = context.new_page()
        try:
            page.goto(authorize_url(server))
            expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"))
            page.locator("#theme-btn-light").click()
            expect(page.locator("html")).not_to_have_class(re.compile(r"\bdark\b"))
            page.reload()
            expect(page.locator("html")).not_to_have_class(re.compile(r"\bdark\b"))
            page.locator("#theme-btn-dark").click()
            expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"))
            page.locator("#theme-btn-light").click()
            expect(page.locator("html")).not_to_have_class(re.compile(r"\bdark\b"))
            page.locator("#tab-login").focus()
            page.keyboard.press("ArrowRight")
            expect(page.locator("#view-register")).to_be_visible()
            page.locator("#reg-submit-btn").click()
            expect(page.locator("#form-error")).to_have_text("请输入 2–20 位中文、字母、数字或下划线用户名。")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            box = page.locator("#auth-card").bounding_box()
            assert box["x"] >= 0 and box["x"] + box["width"] <= 375
            assert page.locator("#reg-submit-btn").bounding_box()["width"] > 250

            page.goto(f"{server.base_url}/sso/authorize?state=expired")
            expect(page.locator("#view-expired")).to_be_visible()
            expect(page.locator("#mode-switcher")).to_be_hidden()
            expect(page.locator("#view-login")).to_be_hidden()
        finally:
            context.close()


def test_notice_colors_follow_live_theme_with_readable_text(chromium):
    contrast = """selector => {
      const element = document.querySelector(selector), s = getComputedStyle(element);
      const bg = selector === '#toast-text' ? getComputedStyle(document.querySelector('#toast-box')).backgroundColor : s.backgroundColor;
      const luminance = color => {
        const v = color.match(/[\\d.]+/g).slice(0,3).map(Number).map(x => {
          x /= 255; return x <= .04045 ? x / 12.92 : ((x + .055) / 1.055) ** 2.4;
        });
        return .2126*v[0] + .7152*v[1] + .0722*v[2];
      };
      const l = [luminance(s.color), luminance(bg)].sort((a,b)=>a-b);
      return {ratio:(l[1]+.05)/(l[0]+.05),background:bg};
    }"""
    with AuthServer() as server:
        context = chromium.new_context(viewport={"width": 375, "height": 812})
        page = context.new_page()
        try:
            page.goto(authorize_url(server))
            page.locator('#tab-register').click()
            page.locator('#reg-submit-btn').click()
            expect(page.locator('#toast-container')).to_have_attribute('data-kind', 'error')
            colors = []
            for theme in ['dark', 'light']:
                page.locator('#theme-btn-' + theme).click()
                page.wait_for_timeout(50)
                style = page.evaluate(contrast, '#toast-text')
                assert style['ratio'] >= 4.5
                colors.append(style['background'])
            assert colors[0] != colors[1]
            page.evaluate("showToast('操作成功', 'success', {label:'继续', onClick:()=>{}})")
            expect(page.locator('#toast-action')).to_be_visible()
            for theme in ['light', 'dark']:
                page.locator('#theme-btn-' + theme).click()
                page.wait_for_timeout(50)
                for selector in ['#toast-text', '#toast-action']:
                    assert page.evaluate(contrast, selector)['ratio'] >= 4.5
        finally:
            context.close()


def test_network_failure_allows_retry_and_double_click_does_not_resubmit(chromium):
    with AuthServer(demo_accounts=True) as server:
        context = chromium.new_context()
        page = context.new_page()
        try:
            page.goto(authorize_url(server))
            page.locator("#login-username").fill("admin")
            demo_password = server.demo_passwords["admin"]
            page.locator("#login-password").fill(demo_password)
            page.route("**/sso/api/login", lambda route: route.abort())
            page.locator("#login-submit-btn").click()
            expect(page.locator("#form-error")).to_contain_text("无法连接登录服务")
            expect(page.locator("#login-submit-btn")).to_be_enabled()
            expect(page.locator("#login-password")).to_have_value(demo_password)
            page.unroute("**/sso/api/login")
            calls = []
            page.on("request", lambda request: calls.append(request.url)
                    if request.url.endswith(("/api/login", "/api/authorize")) else None)
            page.locator("#view-login").evaluate("form => { form.requestSubmit(); form.requestSubmit(); }")
            expect(page.locator("#view-accounts")).to_be_visible()
            assert len(calls) == 1
            page.locator('#account-options input[value="ent-42"]').check()
            page.route("**/sso/api/authorize", lambda route: route.abort())
            assert page.locator("#account-choice").evaluate("""form => {
              form.requestSubmit(); form.requestSubmit();
              document.querySelector('#choose-other-account').dispatchEvent(new MouseEvent('click'));
              return [...document.querySelectorAll('#view-accounts input, #view-accounts button')].every(el => el.disabled);
            }""")
            expect(page.locator("#form-error")).to_contain_text("无法连接登录服务")
            expect(page.locator("#view-accounts")).to_be_visible()
            expect(page.locator("#choose-other-account")).to_be_enabled()
            expect(page.locator("#choose-register-account")).to_be_enabled()
            expect(page.locator('#account-options input[value="ent-42"]')).to_be_checked()
            page.unroute("**/sso/api/authorize")
            calls.clear()
            page.locator("#account-choice").evaluate("form => { form.requestSubmit(); form.requestSubmit(); }")
            expect(page.locator("#view-success")).to_be_visible()
            assert len([url for url in calls if url.endswith("/api/authorize")]) == 1
            expect(page.locator("#logged-user-display")).to_have_text("演示账号（示例科技）")
            page.reload()
            expect(page.locator("#view-success")).to_be_visible()
        finally:
            context.close()


def test_reference_animation_controls_input_details_and_webgl_recovery(chromium):
    with AuthServer() as server:
        context = chromium.new_context(viewport={"width": 840, "height": 922})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            page.goto(authorize_url(server))
            page.evaluate("document.fonts.ready")
            assert page.locator("#bg-btn-0, #bg-btn-1, #bg-btn-2, #audio-toggle-btn").count() == 0
            assert page.locator("header button").count() == 2
            names = page.evaluate("document.getAnimations().map(a => a.animationName).filter(Boolean)")
            assert {"rotateBeam", "haloBreathe", "waveFlow"} <= set(names)
            expect(page.locator("#theme-btn-dark")).to_have_attribute("aria-pressed", "true")
            card = page.locator("#auth-card")
            box = card.bounding_box()
            page.mouse.move(box["x"] + 50, box["y"] + 60)
            expect(card).to_have_css("--spotlight-opacity", "1")
            page.wait_for_function("() => Math.abs(tiltX) > .2 && Math.abs(tiltY) > .2")
            assert card.evaluate("el => el.style.transform") != "rotateX(0deg) rotateY(0deg)"
            # Bottom corners must follow the pointer in opposite directions,
            # then settle without feeding transformed geometry back into motion.
            page.mouse.move(box["x"] + 18, box["y"] + box["height"] - 18, steps=12)
            page.wait_for_function("() => tiltX < -1 && tiltY < -1")
            assert abs(float(card.evaluate("el=>el.style.getPropertyValue('--mouse-y').replace('px','')")) - (box["height"] - 18)) < 1
            page.mouse.move(box["x"] + box["width"] - 18, box["y"] + box["height"] - 18, steps=12)
            page.wait_for_function("() => tiltX < -1 && tiltY > 1")
            page.wait_for_function("() => tiltX === targetTiltX && tiltY === targetTiltY")
            previous = card.evaluate("el => el.style.transform")
            page.mouse.move(box["x"] + box["width"] - 18, box["y"] + box["height"] - 18)
            page.wait_for_timeout(200)
            assert card.evaluate("el => el.style.transform") == previous
            page.mouse.move(0, 0)
            expect(card).to_have_css("--spotlight-opacity", "0")
            page.wait_for_function("() => tiltX === 0 && tiltY === 0")
            # Outside the card, the page's grid and shader still follow the mouse.
            page.mouse.move(800, 30)
            page.wait_for_timeout(250)
            alpha = page.evaluate("document.querySelector('#spatial-canvas').getContext('2d').getImageData(112,840,1,1).data[3]")
            page.mouse.move(112, 840, steps=12)
            page.wait_for_function("minimum => document.querySelector('#spatial-canvas').getContext('2d').getImageData(112,840,1,1).data[3] > minimum", arg=alpha + 20)
            page.wait_for_function("() => {const gl=document.querySelector('#webgl-canvas').getContext('webgl'); const p=gl.getParameter(gl.CURRENT_PROGRAM);const v=gl.getUniform(p,gl.getUniformLocation(p,'u_mouse'));return v[0]<.25 && v[1]<.2}")
            page.locator("#login-username").fill("用户名2026")
            expect(page.locator("#login-verified-badge")).to_be_visible()
            page.locator("#login-user-clear").click()
            expect(page.locator("#login-username")).to_be_empty()
            expect(page.locator("#login-user-clear")).to_be_hidden()
            page.locator("#login-password").fill("secret")
            page.locator('[data-password="login-password"]').click()
            expect(page.locator("#login-password")).to_have_attribute("type", "text")
            expect(page.locator('[data-password="login-password"]')).to_have_attribute("aria-pressed", "true")
            page.locator("#remember-me").focus()
            page.keyboard.press("Space")
            expect(page.locator("#remember-me")).not_to_be_checked()
            page.keyboard.press("Space")
            expect(page.locator("#remember-me + span svg")).to_have_css("opacity", "1")
            page.locator("#tab-register").click()
            page.locator("#reg-password").fill(PASSWORD)
            expect(page.locator("#strength-bar-4")).to_have_class(re.compile("bg-emerald-500"))
            expect(page.locator("#view-login")).to_have_attribute("inert", "")
            page.locator("#reg-username").fill("新用户")
            page.locator("#reg-email").fill(EMAIL)
            expect(page.locator('#reg-email')).to_have_value(EMAIL)
            expect(page.locator('#reg-email-wrap')).to_have_class(re.compile('slot-valid'))
            # 确认实际 GLSL 绘制，且设备丢失图形上下文后能恢复，不丢表单。
            assert page.evaluate("document.querySelector('#webgl-canvas').getContext('webgl').getParameter(0x8B8D) !== null")
            page.evaluate("window.testGL=document.querySelector('#webgl-canvas').getContext('webgl').getExtension('WEBGL_lose_context'); testGL.loseContext()")
            page.wait_for_timeout(150)
            page.evaluate("testGL.restoreContext()")
            page.wait_for_function("() => !document.querySelector('#webgl-canvas').getContext('webgl').isContextLost()")
            expect(page.locator("#reg-username")).to_have_value("新用户")
            assert not errors
        finally:
            context.close()




def test_small_screens_and_reduced_motion_remain_usable(chromium):
    with AuthServer() as server:
        context = chromium.new_context(viewport={"width": 320, "height": 740}, reduced_motion="reduce", is_mobile=True, has_touch=True)
        page = context.new_page()
        try:
            page.goto(authorize_url(server) + "&motion=system")
            for mode in ("login", "register"):
                page.evaluate("mode => switchMode(mode)", mode)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert page.locator("#auth-card").bounding_box()["x"] >= 0
            page.mouse.move(100, 300)
            assert page.locator("#auth-card").evaluate("e => e.style.transform") in ("", "rotateX(0deg) rotateY(0deg)")
            before = page.locator("#webgl-canvas").screenshot()
            page.wait_for_timeout(100)
            assert page.locator("#webgl-canvas").screenshot() == before
            page.locator("#theme-btn-light").click()
            expect(page.locator("#theme-btn-light")).to_have_attribute("aria-pressed", "true")
            assert page.locator("#webgl-canvas").screenshot() != before
        finally:
            context.close()


@pytest.mark.parametrize("width", [560, 1000])
def test_desktop_entry_keeps_requested_motion_when_os_animations_are_disabled(chromium, width):
    """The user's Windows setup must not silently turn the reference into a static page."""
    with AuthServer() as server:
        context = chromium.new_context(viewport={"width": width, "height": 900}, reduced_motion="reduce")
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            # Same ticket endpoint and URL used by the desktop account menu.
            page.goto(authorize_url(server))
            assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
            expect(page.locator("html")).to_have_attribute("data-motion", "full")
            assert page.evaluate("!motionPreference.matches")
            expect(page.locator(".pulse-wave-path")).to_have_css("animation-duration", "3.2s")
            expect(page.locator(".pulse-wave-path")).to_have_css("animation-iteration-count", "infinite")
            start = page.locator(".pulse-wave-path").evaluate("el => el.getAnimations()[0].currentTime")
            page.wait_for_function("start => document.querySelector('.pulse-wave-path').getAnimations()[0].currentTime > start + 100", arg=start)
            card = page.locator("#auth-card")
            box = card.bounding_box()
            page.mouse.move(box["x"] + 20, box["y"] + box["height"] - 20, steps=12)
            expect(card).to_have_css("--spotlight-opacity", "1")
            page.wait_for_function("() => tiltX < -1 && tiltY < -1")
            assert card.evaluate("el => getComputedStyle(el).transform") != "none"
            page.mouse.move(box["x"] + box["width"] - 20, box["y"] + box["height"] - 20, steps=12)
            page.wait_for_function("() => tiltX < -1 && tiltY > 1")
            # Below the card, both the architectural grid and page background react.
            page.mouse.move(width - 10, 10)
            page.wait_for_timeout(200)
            alpha = page.evaluate("document.querySelector('#spatial-canvas').getContext('2d').getImageData(112,840,1,1).data[3]")
            page.mouse.move(112, 840)
            page.wait_for_function("base => document.querySelector('#spatial-canvas').getContext('2d').getImageData(112,840,1,1).data[3] > base + 20", arg=alpha)
            assert page.evaluate("() => {switchMode('register'); return document.querySelector('#auth-well').getAnimations().length > 0}")
            expect(page.locator("#view-register")).to_be_visible()
            assert not errors
        finally:
            context.close()


def test_explicit_motion_mode_can_follow_system_and_updates_css_and_canvas(chromium):
    with AuthServer() as server:
        context = chromium.new_context(reduced_motion="reduce")
        page = context.new_page()
        try:
            page.goto(authorize_url(server) + "&motion=system")
            assert page.evaluate("motionPreference.matches")
            expect(page.locator("html")).to_have_attribute("data-motion", "system")
            expect(page.locator(".pulse-wave-path")).to_have_css("animation-iteration-count", "1")
            page.emulate_media(reduced_motion="no-preference")
            page.wait_for_function("() => !motionPreference.matches")
            expect(page.locator(".pulse-wave-path")).to_have_css("animation-iteration-count", "infinite")
            page.goto(authorize_url(server) + "&motion=reduce")
            assert page.evaluate("motionPreference.matches")
            expect(page.locator("html")).to_have_attribute("data-motion", "reduce")
            expect(page.locator(".pulse-wave-path")).to_have_css("animation-iteration-count", "1")
        finally:
            context.close()
