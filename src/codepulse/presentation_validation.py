"""Compatibility alias forwarding to :mod:`codepulse.documents.presentation_validation`."""
from __future__ import annotations

import importlib
import sys

sys.modules[__name__] = importlib.import_module("codepulse.documents.presentation_validation")
