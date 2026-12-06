"""Compatibility alias forwarding to :mod:`codepulse.media.comfyui_image`."""
from __future__ import annotations

import importlib
import sys

sys.modules[__name__] = importlib.import_module("codepulse.media.comfyui_image")
