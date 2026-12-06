"""Compatibility alias forwarding to :mod:`codepulse.media.image_generation`."""
from __future__ import annotations

import importlib
import sys

sys.modules[__name__] = importlib.import_module("codepulse.media.image_generation")
