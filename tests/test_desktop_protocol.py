"""Browser return links cannot become arbitrary launcher arguments."""
from pathlib import Path
import importlib.util
import sys

import pytest

from codepulse.desktop.shell import desktop_instance
from codepulse.desktop.shell import desktop_protocol


@pytest.mark.parametrize("uri", ["codepulse://open", "codepulse://open/", "CODEPULSE://OPEN"])
def test_open_link_activates_the_existing_window(monkeypatch, uri):
    activated = []
    monkeypatch.setattr(desktop_instance, "activate_existing_window", lambda: activated.append(True) or True)
    assert desktop_protocol.handle_open_uri(uri)
    assert activated == [True]


@pytest.mark.parametrize("uri", ["codepulse://other", "codepulse://open?token=secret",
                                "codepulse://open#secret", 'codepulse://open" --other',
                                "https://example.com", "codepulse://open/path"])
def test_unsupported_links_never_activate_a_window(monkeypatch, uri):
    monkeypatch.setattr(desktop_instance, "activate_existing_window",
                        lambda: pytest.fail("An unsupported URI must never activate the desktop"))
    with pytest.raises(ValueError):
        desktop_protocol.handle_open_uri(uri)


def test_registration_uses_quoted_installed_paths(tmp_path):
    project = tmp_path / "CodePulse 中文 project"
    launcher = project / "scripts/launch_desktop.py"
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    executable = tmp_path / "Python env/pythonw.exe"
    executable.parent.mkdir()
    executable.touch()
    values = desktop_protocol.registration_values(project, executable)
    command = values[(r"shell\open\command", "")]
    assert command == f'"{executable}" -X utf8 "{launcher}" --open-url "%1"'
    assert values[("", "URL Protocol")] == ""


def test_launcher_registration_and_activation_do_not_build_another_app(monkeypatch):
    launcher = Path(__file__).resolve().parents[1] / "scripts/launch_desktop.py"
    spec = importlib.util.spec_from_file_location("desktop_launcher_under_test", launcher)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    monkeypatch.setattr(desktop_protocol, "register_desktop_protocol", lambda project: calls.append("register") or True)
    monkeypatch.setattr(desktop_instance, "activate_existing_window", lambda: calls.append("activate") or True)
    from codepulse.desktop.shell import desktop_launch
    monkeypatch.setattr(desktop_launch, "main", lambda: calls.append("new app"))
    monkeypatch.setattr(sys, "argv", [str(launcher), "--register-url-handler"])
    assert module.main() == 0
    assert calls == ["register"]
    monkeypatch.setattr(sys, "argv", [str(launcher), "--open-url", "codepulse://open"])
    assert module.main() == 0
    assert calls == ["register", "register", "activate"]
    monkeypatch.setattr(sys, "argv", [str(launcher), "--open-url", 'codepulse://open"', "--extra"])
    with pytest.raises(SystemExit):
        module.main()
    assert calls == ["register", "register", "activate"]


def test_closed_app_link_continues_to_the_normal_single_instance_launcher(monkeypatch):
    launcher = Path(__file__).resolve().parents[1] / "scripts/launch_desktop.py"
    spec = importlib.util.spec_from_file_location("desktop_launcher_under_test", launcher)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(desktop_protocol, "register_desktop_protocol", lambda project: True)
    monkeypatch.setattr(desktop_instance, "activate_existing_window", lambda: False)
    from codepulse.desktop.shell import desktop_launch
    calls = []
    monkeypatch.setattr(desktop_launch, "main", lambda: calls.append("guarded launch"))
    monkeypatch.setattr(sys, "argv", [str(launcher), "--open-url", "codepulse://open"])
    module.main()
    assert calls == ["guarded launch"]


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 window enumeration")
def test_activation_skips_browser_with_the_same_title_and_prefers_main_window(monkeypatch):
    import ctypes

    windows = {1: ("Chrome_WidgetWin_1", "CodePulse"),
               2: ("Qt691QWindowIcon", "CodePulse · 团队"),
               3: ("Qt691QWindowIcon", "CodePulse")}
    activated = []

    class User32:
        def __init__(self):
            self.FindWindowW = lambda *args: 0
            self.IsWindowVisible = lambda hwnd: True
            self.GetWindowTextLengthW = lambda hwnd: len(windows[hwnd][1])
            self.GetWindowTextW = lambda hwnd, buffer, size: setattr(buffer, "value", windows[hwnd][1])
            self.GetClassNameW = lambda hwnd, buffer, size: setattr(buffer, "value", windows[hwnd][0])
            self.EnumWindows = lambda callback, param: [callback(hwnd, param) for hwnd in windows]
            self.ShowWindow = lambda *args: True
            self.SetForegroundWindow = lambda hwnd: activated.append(hwnd) or True
            self.BringWindowToTop = lambda *args: True
            self.SetWindowPos = lambda *args: True

    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: User32())
    assert desktop_instance.activate_existing_window()
    assert activated == [3]


def test_connect_uri_obtains_a_new_ticket_and_only_persists_encrypted_credentials(tmp_path):
    import httpx
    from codepulse.account import AccountStore
    from codepulse.account.server import AuthServer, write_client_config

    with AuthServer(allow_test_auth=True) as server:
        write_client_config(server.base_url, config_dir=tmp_path / "account")
        urls = []

        def opener(url):
            urls.append(url)
            assert "continue=1" in url
            assert httpx.get(url + "&auto=1", trust_env=False).status_code == 200
            return True

        assert desktop_protocol.connect_browser_account(root=tmp_path, opener=opener)
        store = AccountStore(tmp_path)
        try:
            session = store.storage.load()
            assert session is not None
            assert session.auth.access_token not in store.storage.path.read_text(encoding="utf-8")
            assert session.auth.refresh_token not in urls[0]
            assert desktop_protocol.valid_desktop_uri("codepulse://connect")
            assert not desktop_protocol.valid_desktop_uri("codepulse://connect?uid=someone")
        finally:
            store.close()
