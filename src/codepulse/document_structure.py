"""Compatibility alias forwarding to :mod:`codepulse.documents.document_structure`."""
from __future__ import annotations

import importlib
import sys

sys.modules[__name__] = importlib.import_module("codepulse.documents.document_structure")
