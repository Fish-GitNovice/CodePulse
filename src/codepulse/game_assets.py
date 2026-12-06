"""Compatibility alias forwarding to :mod:`codepulse.media.game_assets`."""
from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("codepulse.media.game_assets")
sys.modules[__name__] = _target

if __name__ == '__main__':
    raise SystemExit(_target.main())
