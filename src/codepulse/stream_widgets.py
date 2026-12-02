"""Backward-compatible alias for desktop stream widgets.

The implementation now lives at :mod:`codepulse.desktop.chat.desktop_stream_widgets`.
Internal desktop modules import that path directly; this module stays as a
compatibility shim for older callers and tests.
"""
from __future__ import annotations

import sys

from codepulse.desktop.chat import desktop_stream_widgets as _impl

sys.modules[__name__] = _impl
