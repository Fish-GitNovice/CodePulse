"""Launch this checkout's desktop source, regardless of installed package copies."""
from pathlib import Path
import os
import sys


def main():
    project = Path(__file__).resolve().parents[1]
    os.chdir(project)
    sys.path.insert(0, str(project / "src"))
    from codepulse.desktop.shell.desktop_protocol import (
        CONNECT_URI, OPEN_URI, account_root, connect_browser_account,
        handle_open_uri, register_desktop_protocol, valid_desktop_uri,
    )

    arguments = sys.argv[1:]
    if arguments not in ([], ["--register-url-handler"]):
        if len(arguments) != 2 or arguments[0] != "--open-url" or not valid_desktop_uri(arguments[1]):
            raise SystemExit("Unsupported CodePulse launch arguments")
    try:
        registered = register_desktop_protocol(project)
    except OSError:
        # A registry policy failure must not stop the normal desktop launcher.
        registered = False
    if arguments == ["--register-url-handler"]:
        return 0 if registered else 1
    if arguments:
        if arguments[1].casefold().rstrip("/") == CONNECT_URI:
            root = account_root()
            os.environ["CODEPULSE_HOME"] = str(root)
            try:
                connect_browser_account(root=root)
            except Exception:
                import logging
                (root / "logs").mkdir(parents=True, exist_ok=True)
                logging.basicConfig(filename=root / "logs/browser-connect.log", encoding="utf-8", level=logging.ERROR)
                logging.exception("Browser account connection did not complete")
                return 1
        if handle_open_uri(OPEN_URI):
            return 0
    from codepulse.desktop.shell.desktop_launch import main as desktop_main

    desktop_main()


if __name__ == "__main__":
    raise SystemExit(main())
