"""Per-user Windows handler for the browser's fixed open/connect links.

The URI opens/activates the app or starts a fresh browser authorization.
Credentials travel over the verifier-bound polling channel, never in arguments.
"""
from __future__ import annotations

import os
import sys
import hashlib
import webbrowser
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

OPEN_URI = "codepulse://open"
CONNECT_URI = "codepulse://connect"
REGISTRY_KEY = r"Software\Classes\codepulse"

# 合法取值只有下面两个常量，长度上限与字符预筛是第二道：注册表里的 `"%1"`
# 由 Windows 按原样展开，若键值被其它程序改写（或用户手工填了一个含引号、
# 换行的格式串），这里仍能保证只有这两个固定串能走到后续分支。
MAX_URI_LENGTH = 64


def _plausible_uri(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= MAX_URI_LENGTH
            and not any(char in value for char in '\r\n\x00'))


def valid_open_uri(value: str) -> bool:
    return _plausible_uri(value) and value.casefold() in {OPEN_URI, OPEN_URI + "/"}


def valid_desktop_uri(value: str) -> bool:
    return _plausible_uri(value) and value.casefold() in {
        OPEN_URI, OPEN_URI + "/", CONNECT_URI, CONNECT_URI + "/"}


def account_root() -> Path:
    from codepulse import userdirs

    root = userdirs.home().resolve()
    # A browser originally launched from an account-specific environment can
    # inherit CODEPULSE_HOME. The account vault always belongs to its root.
    if root.parent.name == "users" and (root.parent.parent / "account").is_dir():
        return root.parent.parent
    return root


def connect_browser_account(*, root: Path | None = None, opener=None) -> bool:
    """Reauthorize with a fresh verifier and atomically update the local vault.

    The browser has already checked the selected account's password. Its own
    cookie authorizes the new app-owned ticket; the URI contains no credentials.
    A concurrent logout or another account switch cancels this handoff.
    """
    from codepulse.account import AccountStore, AuthConfig, ExternalLinkAuthProvider, SignCanceled
    from codepulse.desktop.shell.desktop_instance import SingleInstance

    root = Path(root or account_root())
    lock = SingleInstance("CodePulseDesktop.BrowserConnect." + hashlib.sha256(str(root).encode()).hexdigest()[:24])
    if not lock.acquire():
        return False
    provider = None
    try:
        def open_continuation(url):
            parts = urlsplit(url)
            query = dict(parse_qsl(parts.query)); query["continue"] = "1"
            target = urlunsplit(parts._replace(query=urlencode(query)))
            return (opener or webbrowser.open)(target)

        provider = ExternalLinkAuthProvider(AuthConfig.load(root / "account"), opener=open_continuation)
        store = AccountStore(root, provider=provider)
        initial_marker = store.storage.marker_token()
        initial = store.storage.load()
        initial_identity = initial.account.identity if initial else None
        session = provider.login(open_browser=True, device_nonce=store.device_nonce())
        current_revision = store.storage.revision()
        current = store.storage.load()
        current_identity = current.account.identity if current else None
        if store.storage.marker_token() != initial_marker or current_identity != initial_identity:
            provider.remove_session(session)
            raise SignCanceled("登录期间账号状态已变化，请重新选择账号。")
        try:
            store.storage.save(session, expected_revision=current_revision, expected_marker=initial_marker)
        except Exception:
            provider.remove_session(session)
            raise
        return True
    finally:
        if provider is not None:
            provider.close()
        lock.release()


def registration_values(project: Path, python: Path) -> dict[tuple[str, str], str]:
    """Build a quoted fixed command; the URI is an argument, never shell code."""
    project, python = project.resolve(), python.resolve()
    launcher = project / "scripts" / "launch_desktop.py"
    if not python.is_file() or not launcher.is_file():
        raise FileNotFoundError("CodePulse desktop launcher is not installed")
    # Force quotes around the interpreter as well, including paths without spaces.
    command = f'"{python}" -X utf8 "{launcher}" --open-url "%1"'
    return {
        ("", ""): "URL:CodePulse",
        ("", "URL Protocol"): "",
        ("DefaultIcon", ""): f'"{project / "src/codepulse/assets/codepulse.ico"}",0',
        (r"shell\open\command", ""): command,
    }


def register_desktop_protocol(project: Path, python: Path | None = None) -> bool:
    """Register for the current Windows user, without elevation or a dialog."""
    if os.name != "nt":
        return False
    import winreg

    executable = Path(python or sys.executable)
    if executable.name.casefold() == "python.exe":
        windowless = executable.with_name("pythonw.exe")
        if windowless.is_file():
            executable = windowless
    values = registration_values(project, executable)
    for (suffix, name), value in values.items():
        path = REGISTRY_KEY + ("\\" + suffix if suffix else "")
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0,
                                winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            try:
                current = winreg.QueryValueEx(key, name)
            except FileNotFoundError:
                current = None
            if current != (value, winreg.REG_SZ):
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    return True


def handle_open_uri(uri: str) -> bool:
    """Activate the existing window; False lets the normal guarded launcher run."""
    if not valid_open_uri(uri):
        raise ValueError("Unsupported CodePulse link")
    from codepulse.desktop.shell.desktop_instance import activate_existing_window

    return activate_existing_window()
