"""Run the desktop redesign's real Qt interaction and geometry checks."""
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
raise SystemExit(subprocess.call([sys.executable, '-m', 'pytest',
                                  str(root / 'tests/test_desktop_redesign.py'),
                                  str(root / 'tests/test_desktop_aether.py'), '-q'], cwd=root))
