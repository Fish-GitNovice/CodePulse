"""CodePulse NEXT 本地端到端验收。Chromium 的请求只转入临时项目的 ASGI TestClient。"""

from pathlib import Path
from urllib.parse import urlsplit

import pytest


@pytest.fixture(scope="module")
def browser():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Chromium not installed")
        app = p.chromium.launch(headless=True)
        yield app
        app.close()


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "crlf",
        "bom",
        "mixed",
        "gbk",
        "stale",
        "unsaved",
        "saving",
        "project",
        "draft",
        "new_chat",
        "leave_sending",
        "reloading",
    ],
)
def test_workbench(tmp_path, browser, case, monkeypatch):
    from playwright.sync_api import expect
    from starlette.testclient import TestClient

    from codepulse.server.app import ServerState, create_app

    for key, sub in [
        ("CODEPULSE_HOME", "home"),
        ("CODEPULSE_AUTOMATION_HOME", "auto"),
        ("CODEPULSE_CACHE_DIR", "cache"),
    ]:
        monkeypatch.setenv(key, str(tmp_path / sub))
    a, b = tmp_path / "one", tmp_path / "two"
    a.mkdir()
    b.mkdir()
    f = a / "sample.txt"
    other = b / f.name
    other.write_bytes(b"other project")
    initial = {
        "bom": b"\xef\xbb\xbffirst\r\none\r\n",
        "mixed": b"first\r\none\n",
        "gbk": "中文原文\none".encode("gbk"),
        "crlf": b"first\r\none\r\n",
    }.get(case, b"first\none")
    f.write_bytes(initial)
    (a / "second.txt").write_bytes(b"next file")
    (b / "check.txt").write_bytes(b"project two")
    state = ServerState(
        token="unit-test-only",
        extra_projects=[a, b],
        allowed_hosts={"testserver"},
        user_config_file=tmp_path / "config.yaml",
    )
    state.projects = lambda scope=None: [a, b]
    page = browser.new_page(viewport={"width": 1660, "height": 930})
    page.set_default_timeout(4000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: d.accept() if case == "reloading" else d.dismiss())
    reload_requested = False
    paused = []
    intercepted = []
    with TestClient(create_app(state)) as client:

        def serve(route):
            req = route.request
            u = urlsplit(req.url)
            if u.hostname != "testserver":
                return route.abort()
            if u.path.endswith("/messages"):
                intercepted.append(req.post_data_json)
                return route.fulfill(
                    status=409, json={"error": "Local: locked", "locked_by": {"client": "local fixture", "pid": 123}}
                )
            res = client.request(
                req.method,
                u.path + ("?" + u.query if u.query else ""),
                content=req.post_data_buffer,
                headers={k: v for k, v in req.headers.items() if k in ("authorization", "content-type")},
            )

            def done():
                route.fulfill(
                    status=res.status_code, body=res.content, content_type=res.headers.get("content-type", "text/plain")
                )

            if case in ("new_chat", "leave_sending") and req.method == "POST" and u.path == "/api/sessions":
                paused.append(done)
            elif (
                (case == "project" or (case == "reloading" and reload_requested))
                and req.method == "GET"
                and u.path == "/api/files/content"
            ):
                paused.append(done)
            elif case == "saving" and req.method == "PUT":
                paused.append(done)
            else:
                done()

        page.route("**/*", serve)
        edit = page.locator("#codeEditor")
        save = page.locator("#btnSaveCode")
        sel = page.locator("#projectSelect")
        try:
            page.goto("http://testserver/#token=unit-test-only")
            one = page.locator(".tree-row-name", has_text="sample.txt")
            one.wait_for()
            assert sel.input_value() == str(a)
            if case in ("new_chat", "leave_sending"):
                prompt = page.locator("#promptInput")
                prompt.fill("first")
                page.locator("#btnSend").click()
                for _ in range(80):
                    if paused:
                        break
                    page.wait_for_timeout(10)
                assert paused
                if case == "leave_sending":
                    sel.select_option(str(b))
                    page.locator(".tree-row-name", has_text="check.txt").wait_for()
                    assert prompt.input_value() == ""
                    paused.pop()()
                    sel.select_option(str(a))
                    expect(prompt).to_have_value("first")
                    assert not intercepted
                    return
                prompt.fill("SECOND DRAFT")
                paused.pop()()
                page.locator("#toast").wait_for()
                assert len(intercepted) == 1 and intercepted[0]["prompt"] == "first"
                assert "SECOND DRAFT" in prompt.input_value()
                page.locator("#restorePrompt").click()
                assert prompt.input_value() == "first"
                page.locator("#restorePrompt").click()
                assert prompt.input_value() == "SECOND DRAFT"
                return
            if case == "draft":
                page.locator("#promptInput").fill("for project one")
                import base64

                img = base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
                )
                page.locator("#imageFileInput").set_input_files(dict(name="one.png", mimeType="image/png", buffer=img))
                page.locator(".att-chip").wait_for()
                sel.select_option(str(b))
                page.locator(".tree-row-name", has_text="check.txt").wait_for()
                page.locator("#promptInput").fill("for project two")
                page.locator("#btnSend").click()
                page.locator("#toast").wait_for()
                assert len(intercepted) == 1 and intercepted[0]["project"] == str(b)
                assert not intercepted[0]["images"]
                sel.select_option(str(a))
                page.locator(".att-chip").wait_for()
                assert page.locator("#promptInput").input_value() == "for project one"
                return
            one.click()
            if case == "project":
                for _ in range(50):
                    if paused:
                        break
                    page.wait_for_timeout(10)
                assert paused
                sel.select_option(str(b))
                page.locator(".tree-row-name", has_text="check.txt").wait_for()
                paused.pop()()
                page.wait_for_timeout(220)
                assert not edit.is_visible()
                assert other.read_bytes() == b"other project"
                return
            else:
                edit.wait_for()
            if case in ("gbk", "mixed"):
                assert not edit.is_editable() and not save.is_enabled()
                assert f.read_bytes() == initial
                return
            updated = edit.input_value().replace("one", "edited")
            edit.fill(updated)
            if case == "reloading":
                reload_requested = True
                page.locator("#tabFiles").click()
                one.click()
                for _ in range(80):
                    if paused:
                        break
                    page.wait_for_timeout(10)
                assert paused
                page.locator("#tabCode").click()
                edit.fill("changed during reload")
                paused.pop()()
                expect(page.locator("#toast")).to_contain_text("已保留当前编辑")
                assert edit.input_value() == "changed during reload"
                assert save.is_enabled()
                return
            if case == "unsaved":
                page.locator("#tabFiles").click()
                page.locator(".tree-row-name", has_text="second.txt").click()
                page.wait_for_timeout(160)
                if not edit.is_visible() or edit.input_value() == "next file":
                    page.locator("#tabFiles").click()
                    one.click()
                    edit.wait_for()
                assert edit.input_value() == updated or b"edited" in f.read_bytes()
                return
            if case == "stale":
                f.write_bytes(b"work saved from a second application")
            save.click()
            if case == "saving":
                for _ in range(50):
                    if paused:
                        break
                    page.wait_for_timeout(10)
                assert paused
                edit.fill("another edit not yet saved")
                paused.pop()()
                page.wait_for_timeout(170)
                assert save.is_enabled() and f.read_text() == updated
                assert edit.input_value() == "another edit not yet saved"
                return
            page.locator("#toast").wait_for()
            if case == "project":
                assert other.read_bytes() == b"other project"
            elif case == "stale":
                assert f.read_bytes() == b"work saved from a second application"
                assert edit.input_value() == updated and save.is_enabled()
                assert "磁盘文件已变化" in page.locator("#toast").inner_text()
                compare = page.locator("#btnCompareCode")
                disk = page.locator("#diskCode")
                compare.click()
                expect(disk).to_have_value("work saved from a second application")
                assert not disk.is_editable() and edit.input_value() == updated
                edit.fill("merge 1")
                f.write_bytes(b"even newer")
                page.locator("#btnUseDiskBase").click()
                assert f.read_bytes() == b"even newer"
                save.click()
                compare.wait_for()
                assert f.read_bytes() == b"even newer" and edit.input_value() == "merge 1"
                compare.click()
                expect(disk).to_have_value("even newer")
                edit.fill("even newer with my changes")
                page.locator("#btnUseDiskBase").click()
                save.click()
                expect(page.locator("#toast")).to_have_text("已保存")
                assert f.read_bytes() == b"even newer with my changes"
                assert not save.is_enabled()
            else:
                assert f.read_bytes() == initial.replace(b"one", b"edited")
        finally:
            page.close()
            assert not errors


def test_save_again_after_growing_beyond_preview_limit(tmp_path):
    import hashlib

    from codepulse.server.app import MAX_FILE_READ_BYTES, _save_text_version

    target = tmp_path / "growing.txt"
    target.write_bytes(b"draft")
    version = hashlib.sha256(target.read_bytes()).hexdigest()
    new_text = "x" * (MAX_FILE_READ_BYTES + 1)
    _, version = _save_text_version(target, new_text, version)
    _save_text_version(target, new_text + "!", version)
    assert target.read_bytes() == (new_text + "!").encode()
