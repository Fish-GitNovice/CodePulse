"""Launch this checkout's desktop source, regardless of installed package copies."""
from pathlib import Path
import os
import sys


def main():
    project = Path(__file__).resolve().parents[1]
    os.chdir(project)
    sys.path.insert(0, str(project / "src"))
    from codepulse.desktop_glass import main as desktop_main

    desktop_main()


if __name__ == "__main__":
    main()
