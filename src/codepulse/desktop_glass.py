"""Whole-window silver acrylic desktop, with opaque text and native controls."""
from __future__ import annotations

from . import desktop_events as events

import asyncio
import ctypes
import difflib
import hashlib
import json
import logging
import math
import queue
import random
import re
import shlex
import shutil
import sys
import threading
import time
from contextlib import nullcontext
from dataclasses import replace
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QByteArray, QDateTime, QEasingCurve, QEvent, QPoint, QPointF, Property, QPropertyAnimation, QRect, QRectF, QSettings, QSignalBlocker, QSize, Qt, QTime, QTimer, QUrl, Signal
from PySide6.QtGui import QBrush, QColor, QCursor, QDesktopServices, QIcon, QImageReader, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPalette, QPen, QPixmap, QRadialGradient, QShortcut
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame,
    QGraphicsDropShadowEffect, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from . import __version__
from . import desktop_panels
from .desktop_attachments import IMAGE_SUFFIXES, MAX_IMAGES, encode_image, image_pixmap, preview_image, read_image
from . import history as prompt_history
from .agent import Phase, ToolEvent
from .desktop_chat import ChatLineEdit, ChatPlainTextEdit, ChatTextBrowser, ChatTranscript, editors_with_selection
from .desktop_commands import (
    DesktopCommandUI,
    completion_candidates,
    configured_mcp_servers,
    new_desktop_registry,
    run_command,
)
from . import desktop_theme as theme
from .desktop_appearance import AppearanceCoordinator, merge_appearance
from . import desktop_typography as typography
from .desktop_typography import FONT_FAMILY, FONT_STACK, FONT_STACK_CSS, load_user_fonts, text_font
from .desktop_wallpaper import bounded_number, compose_background
from .desktop_layout import NavigationSplitter
from .desktop_popup import MENU_ROW_STYLE, POPUP_MARGIN, POPUP_MUTED, POPUP_RULE, WhitePopup
from .desktop_tooltip import TIP_SIDE_PROPERTY, configure_tooltips
from .desktop_navigation import SidebarNavigation
from .desktop_reference import ReferenceChrome
from .desktop_workspace import FileWorkspace, WorkspaceSplitter
from .hook import DispatchResult, Event as HookEvent
from .hook.loader import load as load_hooks
from .memory.instructions import load_instructions
from .memory.manager import MemoryManager
from .permission import PermissionEngine
from .skills.active import ActiveSkills
from .skills.catalog import load_catalog
from .skills.executor import Executor
from .tool import InstallSkillTool, LoadSkillTool, SkillTool, new_default_registry
from .config import ConfigError, load, load_mcp_servers, remove_mcp_server, resolve_config_path, save_providers, upsert_mcp_server, user_config_path
from .conversation import Conversation
from .mcp import MCPManager
from .mcp.trust import remember_trust, server_fingerprint
from .tool import Result
from .worktree_adapter import WorktreeAdapter, open_manager
from .desktop_loop import TurnRunner
from .sessions import delete_session, export_session, list_sessions, rename_session
from .session.controller import SessionController, SessionHost
from .session.projects import ProjectRegistry, ProjectView
from .session.hooks import HookBinding
from .session.backends import ProjectBackend
from .desktop_conversations import DesktopConversationView, SESSION_PROJECT_ROLE


WINDOW_RADIUS = 8
# 背景流光/星点的刷新周期，以及"多久没有用户操作就停掉它"。
LIGHT_INTERVAL_MS = 160
IDLE_ANIMATION_SECONDS = 6.0
# 这些事件代表"用户还在操作"：动画续期。Paint / Timer 之类的内部事件不算，
# 否则一切换到空闲就又被自己的重绘续上了。
_ACTIVITY_EVENTS = frozenset({
    QEvent.Type.MouseMove,
    QEvent.Type.MouseButtonPress,
    QEvent.Type.MouseButtonRelease,
    QEvent.Type.MouseButtonDblClick,
    QEvent.Type.Wheel,
    QEvent.Type.KeyPress,
    QEvent.Type.Resize,
})
CHAT_FONT = FONT_FAMILY
# 权限档位的高亮色由 desktop_theme.accent() 提供：弹层里当前项的标题/说明/勾选，
# 以及折叠态胶囊都用它。取色函数是为了让主题切换能生效——不能在导入期冻成常量。
#
# 三档权限：标题、模式键、说明、图标。模式键沿用 default/acceptEdits/bypassPermissions，
# 以免动到 preferences 持久化、/permission 命令与子 Agent 的 permissionMode 解析。
#
# 说明文字取自产品文案（参考图）。注意它与引擎当前判定**并非逐字等价**：文案承诺
# 「请求批准」只在编辑外部文件与联网时询问、「帮我批准」只对检测到的风险操作询问，
# 而 engine.check 目前对项目内写入和 bash 命令仍会逐次询问（问得比文案多，方向是更严
# 而非更松）。按用户决定，本轮只对齐界面与文案、不放宽判定；要真正一致需改引擎语义。
PERMISSION_CHOICES = (
    ("请求批准", "default", "编辑外部文件和使用互联网时始终询问", "permission-request"),
    ("帮我批准", "acceptEdits", "仅对检测到的风险操作请求批准", "permission-approve"),
    ("完全访问权限", "bypassPermissions", "可不受限制地访问互联网和你电脑上的任何文件", "permission-full"),
)
# 折叠态胶囊上的短名：图一中该档位显示的是「完全访问」而不是全称。
PERMISSION_SHORT_TITLES = {
    "default": "请求批准",
    "acceptEdits": "帮我批准",
    "bypassPermissions": "完全访问",
}

# 能力模式三档：控制 AI 生成代码时的详细程度与篇幅。
# data 值作为持久化键；description 是下拉展开时每档的说明；prompt 是注入系统提示词、
# 直接作用于代码生成流程的行为约束。
CAPABILITY_MODES = (
    ("快速", "fast", "优先响应速度与简短输出，适合简单任务", "力求精炼：直接给出最小可用实现，省略无关解释、样板与防御性代码。"),
    ("均匀", "balanced", "在质量与篇幅之间保持平衡（默认）", "默认档位：完整实现并给出必要说明，篇幅与解释点到为止，不冗长。"),
    ("极致", "thorough", "追求最完整、最高质量的生成结果", "完整详尽：给出生产级实现、边界处理、注释与说明，宁可更长也要讲透。"),
)
# data → 提示词，供 TurnRunner 注入生成流程时快速查找。
CAPABILITY_PROMPTS = {mode: prompt for _title, mode, _desc, prompt in CAPABILITY_MODES}
CAPABILITY_TITLES = {mode: title for title, mode, _desc, _prompt in CAPABILITY_MODES}
CAPABILITY_DEFAULT = "balanced"

# 能力模式 → 顶栏状态线的脉动周期（毫秒）。一档一个节奏，让"快/均匀/极致"
# 在视觉上也能被感觉到：快速档心跳更急促（周期短），极致档更沉稳（周期长）。
# 键与 CAPABILITY_PROMPTS 一致；查不到时用 CAPABILITY_DEFAULT 的档位。
CAPABILITY_PULSE_MS = {
    "fast": 1500,
    "balanced": 2600,
    "thorough": 4000,
}
CAPABILITY_PULSE_FALLBACK = CAPABILITY_PULSE_MS[CAPABILITY_DEFAULT]
_ICON_CACHE: dict[tuple[str, str, int], QPixmap] = {}

# /mcp 的用法文本。桌面端与终端版共用同一套子命令语义；写清楚"Server 会以你的身份
# 在本机运行"，因为 /mcp add 会把命令原样落进 .codepulse.yaml 并在下一轮执行。
MCP_COMMAND_USAGE = (
    "用法：\n"
    "  /mcp                                                          查看已配置的服务与连接状态\n"
    "  /mcp add <名称> <命令> [参数...] [-e KEY=VALUE ...]           添加本地 stdio 服务并验证连接\n"
    "  /mcp add <名称> <http(s)://地址> [-H KEY=VALUE ...]           添加远程 HTTP 服务并验证连接\n"
    "  /mcp remove <名称>                                            断开并从项目配置移除\n"
    "示例：/mcp add github npx -y @modelcontextprotocol/server-github -e GITHUB_TOKEN=xxx\n"
    "注意：Server 会以你的身份在本机运行，只添加可信来源。"
)
# 验证连接的超时：MCP 单个 Server 的连接超时是 30 秒，留一点余量。
MCP_PROBE_TIMEOUT = 45.0
# 队员邮箱的轮询间隔，与终端版一致。
TEAM_POLL_SECONDS = 0.5
# 停止队员是一次取消操作，不该让界面等太久。
TEAM_STOP_TIMEOUT = 15.0


def permission_icon(name: str, color: str, size: int = 18, dpr: float = 1.0) -> QPixmap:
    """把 assets 下的权限图标按指定颜色渲染成位图。

    SVG 里用 `currentColor` 占位，这里替换成实际颜色：同一枚图标未选中时是墨色、
    选中时是橙色，靠换色而不是准备两套资源。位图按 (图标, 颜色, 尺寸, dpr) 缓存。

    `dpr` 必须传绘制目标的 devicePixelRatio：位图按物理像素渲染、再标回逻辑尺寸。
    否则在 150%/200% 缩放的屏幕上，18px 的位图会被放大插值，图标看起来是糊的。
    """
    ratio = max(1.0, float(dpr))
    key = (name, color, size, ratio)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached
    source = Path(__file__).parent / "assets" / f"{name}.svg"
    svg = source.read_text(encoding="utf-8").replace("currentColor", color)
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pixmap = QPixmap(round(size * ratio), round(size * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # 必须显式给目标矩形：只传 painter 时 QSvgRenderer 对 dpr>1 的目标会算错
        # 视口，把 24x24 的 viewBox 放大画出界，只剩一段弧。
        renderer.render(painter, QRectF(0, 0, size, size))
    _ICON_CACHE[key] = pixmap
    return pixmap

STYLE = """
QWidget { background: transparent; color: #202124; font-family: __FONT__; font-size: 14px; font-weight: 500; }
QLabel { border: none; }
QFrame#sidebar { background: transparent; border: none; }
QFrame#composer { background: transparent; border: none; }
QLabel#brand { font-size: 19px; font-weight: 650; color: #243950; }
QLabel#agentBadge, QLabel#badge { color: #47637c; background: rgba(244, 250, 255, 211); border: 1px solid rgba(255,255,255,225); border-radius: 7px; padding: 3px 7px; font-size: 12px; }
QLabel#hero { font-size: 31px; font-weight: 550; color: #17364f; letter-spacing: 4px; }
QLabel#muted { color: #626970; font-size: 14px; }
QLabel#sideHeading { color: #38454f; font-size: 14px; font-weight: 500; }
QPlainTextEdit#promptInput { font-size: 14px; color: #202124; }
QLabel#composerKicker { color: #526b82; font-size: 12px; font-weight: 600; }
QLabel#modeBadge { color: #2d5277; background: rgba(226,240,255,222); border: 1px solid rgba(145,184,224,165); border-radius: 11px; padding: 5px 10px; font-size: 12px; }
QPushButton { background: rgba(255,255,255,48); border: 1px solid rgba(255,255,255,0); border-radius: 10px; padding: 8px 13px; }
QPushButton:hover { background: rgba(255,255,255,120); border-color: rgba(255,255,255,180); }
QPushButton:pressed { background: rgba(221,227,233,140); }
QPushButton:focus { border-color: #aeb8c5; }
QPushButton#newChat { background: rgba(255,255,255,75); border-color: rgba(255,255,255,200); border-radius: 12px; }
QPushButton#projectButton { background: transparent; font-weight: 500; padding: 0; text-align: left; }
QPushButton#projectButton[projectActive="true"] { font-weight: 700; }
QPushButton#addAttachment { background: rgba(238,242,246,130); border-radius: 19px; padding: 0; font-size: 25px; }
QPushButton#attachmentRemove { background: transparent; border: none; padding: 0; font-size: 17px; }
QPushButton#send { background: rgba(117,132,150,185); border: 1px solid rgba(255,255,255,125); color: white; border-radius: 19px; font-size: 23px; padding: 0; }
QPushButton#send:hover { background: rgba(100,118,139,225); }
QPushButton#send:disabled { background: rgba(159,172,188,100); color: rgba(255,255,255,225); }
QPushButton#windowButton { border: none; border-radius: 8px; padding: 0; color: #4c5560; font-size: 18px; }
QPushButton#closeButton { border: none; border-radius: 8px; padding: 0; color: #4c5560; font-size: 20px; }
QPushButton#closeButton:hover { color: white; background: rgba(204,85,95,190); }
QPushButton#topBarTool { background: transparent; border: none; border-radius: 8px; padding: 0; }
QPushButton#topBarTool:hover { background: #eceef1; }
QPushButton#topBarPill { background: transparent; border: 1px solid #adb5bf; border-radius: 15px; padding: 0 13px; color: #23272c; font-size: 13px; font-weight: 600; }
QPushButton#topBarPill:hover { background: #f0f2f4; }
QPushButton#topBarCircle { background: transparent; border: 1px solid #adb5bf; border-radius: 15px; padding: 0; }
QPushButton#topBarCircle:hover { background: #f0f2f4; }
QPushButton#windowButton:hover { background: #eceef1; }
QPushButton#sparkBadge { background: #fbe7f0; border: none; border-radius: 15px; padding: 0 13px; color: #2568dd; font-size: 13px; font-weight: 600; }
QLabel#crumbProject { color: #1f1f1f; font-size: 14px; font-weight: 600; }
QLabel#crumbTitle { color: #333b44; font-size: 14px; }
QLabel#crumbSep { color: #b0b4b9; font-size: 12px; }
QLabel#crumbDot { color: #4b525a; font-size: 8px; }
QListWidget, QTextBrowser, QPlainTextEdit { background: transparent; border: none; selection-background-color: rgba(206,216,229,155); selection-color: #303941; outline: none; }
QListWidget#sessionList { font-size: 14px; padding: 0; }
QListWidget#sessionList::item { height: 30px; padding: 3px 5px; margin: 1px 0; border: none; border-radius: 7px; }
QListWidget#sessionList::item:hover { background: rgba(220,225,231,105); }
QListWidget#sessionList::item:selected { background: rgba(220,225,231,160); border: none; color: #202124; }
QListWidget::item { padding: 5px 10px; margin: 2px 0; border: 1px solid transparent; border-left: 3px solid transparent; border-radius: 9px; }
QListWidget::item:hover { background: rgba(248,252,255,175); }
QListWidget::item:selected { background: rgba(214,232,251,232); border: 1px solid rgba(151,187,225,180); border-left: 3px solid #438bd8; color: #173b5e; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 13px 0; }
QScrollBar::handle:vertical { background: rgba(126,143,160,95); border-radius: 3px; min-height: 25px; margin: 0 2px; }
QScrollBar::handle:vertical:hover { background: rgba(126,143,160,140); }
QScrollBar::sub-line:vertical { background: transparent; border: none; height: 13px; subcontrol-origin: margin; subcontrol-position: top; }
QScrollBar::add-line:vertical { background: transparent; border: none; height: 13px; subcontrol-origin: margin; subcontrol-position: bottom; }
QScrollBar::up-arrow:vertical { image: url("__ASSETS__/scroll-up.svg"); width: 8px; height: 6px; }
QScrollBar::down-arrow:vertical { image: url("__ASSETS__/scroll-down.svg"); width: 8px; height: 6px; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
"""
STYLE = STYLE.replace("__ASSETS__", (Path(__file__).parent / "assets").as_posix())
# 字族只有一个来源（desktop_typography.FONT_STACK），别在样式表里另写一份。
STYLE = STYLE.replace("__FONT__", FONT_STACK_CSS)


def acrylic_tint() -> int:
    """亚克力 tint 的打包值，跟着主题走。

    字节序是 `0xAABBGGRR`（RGBA 反着排），不能直接拼——拼错了就是红蓝互换，
    在几乎全透明时看不出来，一旦深色档把 alpha 提上去就会显形。
    浅色档是几乎透明的暖白，深色档换成压暗的冷黑；写死浅色档的话，深色界面
    背后会透出一片发亮的壁纸，整个"深色"就白做了。
    """
    tint = theme.color(242, 243, 245, 16)
    return ((tint.alpha() << 24) | (tint.blue() << 16) | (tint.green() << 8) | tint.red()) & 0xFFFFFFFF


def apply_acrylic(widget: QWidget) -> bool:
    """Apply blur to the native window; alpha is confined to background painting."""
    if sys.platform != "win32":
        return False
    class Accent(ctypes.Structure):
        _fields_ = [("state", ctypes.c_int), ("flags", ctypes.c_int),
                    ("tint", ctypes.c_uint), ("animation", ctypes.c_int)]
    class Composition(ctypes.Structure):
        _fields_ = [("attribute", ctypes.c_int), ("data", ctypes.c_void_p), ("size", ctypes.c_size_t)]
    class Margins(ctypes.Structure):
        _fields_ = [(name, ctypes.c_int) for name in ("left", "right", "top", "bottom")]
    try:
        hwnd = int(widget.winId())
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm.DwmExtendFrameIntoClientArea.argtypes = [wintypes.HWND, ctypes.POINTER(Margins)]
        for attribute, value in ((20, 0), (33, 2), (38, 1), (34, 0xFFFFFFFE)):
            setting = ctypes.c_uint(value)
            dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(setting), 4)
        dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(Margins(-1, -1, -1, -1)))
        # A very light acrylic tint keeps the wallpaper visible on Windows 11.
        accent = Accent(4, 0, acrylic_tint(), 0)
        data = Composition(19, ctypes.cast(ctypes.byref(accent), ctypes.c_void_p), ctypes.sizeof(accent))
        native = ctypes.windll.user32.SetWindowCompositionAttribute
        native.argtypes = [wintypes.HWND, ctypes.POINTER(Composition)]
        native.restype = wintypes.BOOL
        return bool(native(hwnd, ctypes.byref(data)))
    except (AttributeError, OSError):
        return False


def clip_native_glass(widget, radius):
    """Clip acrylic to a rounded physical-pixel region at the screen's DPI."""
    if sys.platform != "win32":
        widget.clearMask()
        return
    native, gdi = ctypes.windll.user32, ctypes.windll.gdi32
    native.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    native.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
    gdi.CreateRoundRectRgn.argtypes = [ctypes.c_int]*6
    gdi.CreateRoundRectRgn.restype = wintypes.HRGN
    gdi.DeleteObject.argtypes = [wintypes.HANDLE]
    hwnd = int(widget.winId())
    bounds = wintypes.RECT()
    if not native.GetWindowRect(hwnd, ctypes.byref(bounds)):
        return
    width, height = bounds.right-bounds.left, bounds.bottom-bounds.top
    diameter = round(radius*widget.devicePixelRatio()*2)
    shape = (hwnd, width, height, diameter, widget.isMaximized())
    if getattr(widget, "_native_shape", None) == shape:
        return
    widget._native_shape = shape
    region = None if widget.isMaximized() else gdi.CreateRoundRectRgn(0, 0, width+1, height+1, diameter, diameter)
    if not region and not widget.isMaximized():
        widget._native_shape = None
        return
    if not native.SetWindowRgn(hwnd, region, True):
        if region:
            gdi.DeleteObject(region)
        widget._native_shape = None


def label(text: str, name="", *, font_size=None) -> QLabel:
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        item.setObjectName(name)
    if font_size:
        item.setStyleSheet(f"font-size: {font_size}px;")
    return item


def paint_lens(painter, rect, radius, *, strength=1.0, hover=False):
    """Raised glass control with enough fill to read over a detailed image."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    area = QRectF(rect).adjusted(1, 1, -1, -1)
    radius = min(radius, area.height()/2)
    body = QLinearGradient(area.topLeft(), area.bottomLeft())
    body.setColorAt(0, theme.color(255, 255, 255, round((208 if hover else 185)*strength)))
    body.setColorAt(.3, theme.color(250, 251, 252, round((170 if hover else 148)*strength)))
    body.setColorAt(1, theme.color(239, 242, 246, round((182 if hover else 160)*strength)))
    path = QPainterPath()
    path.addRoundedRect(area, radius, radius)
    painter.fillPath(path, body)
    edge = QLinearGradient(area.topLeft(), area.bottomRight())
    edge.setColorAt(0, theme.color(255, 255, 255, 235 if hover else 215))
    edge.setColorAt(.45, theme.color(176, 200, 225, 145 if hover else 112))
    edge.setColorAt(1, theme.color(140, 171, 202, 175 if hover else 132))
    painter.setPen(QPen(edge, 1.5 if hover else 1.25))
    painter.drawPath(path)


def paint_panel_surface(widget, painter, name):
    """Paint navigation and workspace with the same window-aligned glass."""
    if name in {"sidebar", "mainGlass"} and not widget.window()._background_pixmap.isNull():
        window = widget.window()
        origin = widget.mapTo(window, QPoint(0, 0))
        clip = window._window_path().translated(-origin.x(), -origin.y())
        bounds = QPainterPath()
        bounds.addRect(QRectF(widget.rect()))
        painter.setClipPath(clip.intersected(bounds))
        painter.save()
        painter.translate(-origin.x(), -origin.y())
        window._paint_background_image(painter, soft=True)
        painter.restore()
        veil = QLinearGradient(0, -origin.y(), 0, window.height()-origin.y())
        opacity = getattr(window, "_appearance_preferences", window.preferences).glass_opacity / 40
        # Different veil strengths separate the panels without an
        # outline, keeping the wallpaper continuous at each boundary.
        alphas = {
            "sidebar": (180, 166, 175) if theme.is_dark() else (242, 236, 240),
            "mainGlass": (138, 126, 136) if theme.is_dark() else (56, 44, 52),
        }[name]
        for stop, alpha in zip((0, .5, 1), alphas):
            tint = QColor(12, 12, 32) if theme.is_dark() and name == "sidebar" else QColor(8, 17, 33) if theme.is_dark() else theme.color(250, 250, 251)
            tint.setAlpha(min(255, round(alpha*opacity)))
            veil.setColorAt(stop, tint)
        painter.fillRect(widget.rect(), veil)
        return True
    if name == "mainGlass":
        return True
    if name == "sidebar":
        # A neutral navigation surface also works without wallpaper.
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        origin = widget.mapTo(widget.window(), QPoint(0, 0))
        surface = widget.window()._window_path().translated(-origin.x(), -origin.y())
        bounds = QPainterPath()
        bounds.addRect(QRectF(widget.rect()))
        fill = QLinearGradient(0, 0, 0, widget.height())
        opacity = getattr(widget.window(), "_appearance_preferences", widget.window().preferences).glass_opacity / 40
        for stop, alpha in ((0, 242), (1, 236)):
            tint = theme.color(250, 250, 251)
            tint.setAlpha(min(255, round(alpha*opacity)))
            fill.setColorAt(stop, tint)
        painter.fillPath(surface.intersected(bounds), fill)
        return True
    return False


class LiquidPanel(QFrame):
    def __init__(self, *, radius=25, strength=.8):
        super().__init__()
        self.radius, self.strength = radius, strength

    def paintEvent(self, event):
        with QPainter(self) as painter:
            name = self.objectName()
            if paint_panel_surface(self, painter, name):
                return
            if name == "composer":
                # composer 是**浅色岛**：卡面不跟主题翻档（用户要求输入框用白底），
                # 所以这里的颜色是字面量、不是 theme.color()——后者在深色档会把
                # 近白按"实体面"规则映射成深灰。卡上子控件的墨色靠
                # `theme.light_surface()` 翻回浅色档（选择器、圆环、附件芯片），
                # 样式表型的子控件靠 `SilverDesktopApp._style_composer_surface()`。
                # 深色档用**半透明白**：纯白压在深壁纸上太扎眼（用户："淡化点"），
                # 透一点壁纸出来就是磨砂感；浅色档保持原本的近实白，一个字面量不动。
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                outer = QRectF(self.rect()).adjusted(.8, .8, -.8, -.8)
                body = QLinearGradient(0, 0, 0, self.height())
                if theme.is_dark():
                    body.setColorAt(0, QColor(255, 255, 255, 208))
                    body.setColorAt(1, QColor(253, 253, 254, 196))
                else:
                    body.setColorAt(0, QColor(255, 255, 255, 252))
                    body.setColorAt(1, QColor(253, 253, 254, 247))
                painter.setBrush(body)
                painter.setPen(QPen(QColor(182, 188, 196, 190 if theme.is_dark() else 220), 1.25))
                radius = 18 if theme.is_dark() else self.radius
                painter.drawRoundedRect(outer, radius, radius)
                return
            # 附件芯片 / 文件夹芯片是画在白色卡上的玻璃，取色也得按浅色档来。
            lens = theme.light_surface() if self.property("lightIsland") else nullcontext()
            with lens:
                paint_lens(painter, self.rect(), self.radius, strength=self.strength, hover=self.underMouse())


class LiquidButton(QPushButton):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._clicked_hover = False
        self._hover_reset_timer = None
        self.pressed.connect(self._hold_clicked_hover)

    def _hold_clicked_hover(self):
        if self.objectName() != "addAttachment" or not self.isEnabled() \
                or not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            return
        self._clicked_hover = True
        if self._hover_reset_timer is None:
            self._hover_reset_timer = QTimer(self)
            self._hover_reset_timer.setInterval(50)
            self._hover_reset_timer.timeout.connect(self._check_clicked_hover)
        self._hover_reset_timer.start()
        self.update()

    def _check_clicked_hover(self):
        # Popup grabs can emit Leave while the pointer is still over its button.
        # Track the actual pointer only while this click state is active.
        if not self.isVisible() or not self.isEnabled() \
                or not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self._reset_clicked_hover()

    def _reset_clicked_hover(self):
        self._clicked_hover = False
        if self._hover_reset_timer is not None:
            self._hover_reset_timer.stop()
        self.update()

    def leaveEvent(self, event):
        if self._clicked_hover:
            self._check_clicked_hover()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._reset_clicked_hover()
        super().hideEvent(event)

    def paintEvent(self, event):
        """`lightIsland` 属性的按钮画在 composer 白卡上，墨色按浅色档取。"""
        if self.property("lightIsland"):
            with theme.light_surface():
                self._paint_button(event)
            return
        self._paint_button(event)

    def _paint_button(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            name = self.objectName()
            if name in {"windowButton", "closeButton"}:
                # Clip full-height segments to the shared outer capsule. There
                # are no inset mini-capsules or spaces between the hit areas.
                panel = self.parentWidget()
                outline = QPainterPath()
                area = QRectF(panel.rect()).translated(-self.x(), -self.y()).adjusted(1, 1, -1, -1)
                outline.addRoundedRect(area, panel.radius, panel.radius)
                painter.setClipPath(outline)
                active = self.underMouse() or self.hasFocus()
                if active:
                    painter.fillRect(self.rect(), theme.color(198, 80, 90, 145) if name == "closeButton" else theme.color(255, 255, 255, 48))
                if self.x() > 0:
                    painter.setPen(QPen(theme.color(125, 144, 162, 38), .65))
                    painter.drawLine(QPointF(.5, 5), QPointF(.5, self.height()-5))
                painter.setPen(QPen(theme.color("white" if name == "closeButton" and active else typography.INK), 1.05))
                x, y = self.width()/2, self.height()/2
                if name == "closeButton":
                    painter.drawLine(QPointF(x-4, y-4), QPointF(x+4, y+4))
                    painter.drawLine(QPointF(x+4, y-4), QPointF(x-4, y+4))
                elif self.property("windowAction") == "minimize":
                    painter.drawLine(QPointF(x-5, y+2), QPointF(x+5, y+2))
                else:
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    if self.window().isMaximized():
                        painter.drawRect(QRectF(x-3, y-5, 8, 8))
                        painter.setBrush(theme.color(239, 244, 249, 95))
                        painter.drawRect(QRectF(x-5, y-3, 8, 8))
                    else:
                        painter.drawRect(QRectF(x-4.5, y-4.5, 9, 9))
                return
            if name in {"settingsPrimary", "settingsGhost"} or self.property("settingsControl"):
                from .desktop_settings_style import palette
                colors = palette()
                area = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
                hover = self.underMouse() and self.isEnabled()
                painter.setFont(self.font())
                if name == "settingsPrimary":
                    fill = colors["accent_end"] if hover else colors["accent"]
                    if self.isDown():
                        fill = colors["accent_end"]
                    if not self.isEnabled():
                        fill = colors["disabled"]
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(fill))
                    painter.drawRoundedRect(area, 6, 6)
                    painter.setPen(QColor(colors["primary_ink"]))
                else:
                    painter.setPen(QPen(QColor(colors["accent"] if hover else colors["border"]), 1))
                    painter.setBrush(QColor(colors["selected"] if self.isDown() else colors["hover"] if hover else colors["field"]))
                    painter.drawRoundedRect(area, 6, 6)
                    painter.setPen(QColor(colors["sub"] if self.isEnabled() else colors["disabled"]))
                if self.hasFocus():
                    painter.setPen(QPen(QColor(colors["accent"]), 1.5))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRoundedRect(area.adjusted(2, 2, -2, -2), 4, 4)
                    painter.setPen(QColor(colors["primary_ink"] if name == "settingsPrimary" else colors["text"]))
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
                                 self.text())
                return
            if name in {"send", "stop"}:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.color("#2874e5" if self.underMouse() else "#3b82f6") if self.isEnabled() else theme.color("#d3dae3"))
                painter.drawEllipse(QRectF(self.rect()).adjusted(3, 3, -3, -3))
                pen = QPen(theme.color("white"), 1.8)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                x, y = self.width()/2, self.height()/2
                if name == "stop":
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.color("white"))
                    painter.drawRoundedRect(QRectF(x-4.5, y-4.5, 9, 9), 1, 1)
                    return
                painter.drawLine(QPointF(x, y+6), QPointF(x, y-6))
                painter.drawLine(QPointF(x-4.5, y-1.5), QPointF(x, y-6))
                painter.drawLine(QPointF(x+4.5, y-1.5), QPointF(x, y-6))
                return
            elif name == "addAttachment":
                if self._clicked_hover or self.underMouse():
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.color(207, 212, 219, 225) if self._clicked_hover
                                     else theme.color(234, 237, 241, 170))
                    painter.drawRoundedRect(QRectF(self.rect()), 8, 8)
                pen = QPen(theme.color(typography.INK if self.isEnabled() else typography.MUTED), 1.7)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                x, y = self.width()/2, self.height()/2
                painter.drawLine(QPointF(x-6, y), QPointF(x+6, y))
                painter.drawLine(QPointF(x, y-6), QPointF(x, y+6))
                return
            elif name == "sidebarNewChat" or name == "sidebarUtility" \
                    or (name == "projectButton" and self.property("sidebarProject")):
                if self.underMouse() or self.isDown():
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.color(220, 225, 231, 160 if self.isDown() else 105))
                    painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 7, 7)
                painter.setPen(QPen(theme.color(typography.INK), 1.6))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                y = self.height()/2
                if name == "sidebarNewChat" and theme.is_dark() and not self.property("sidebarNewLayout"):
                    painter.drawLine(QPointF(10, y), QPointF(22, y))
                    painter.drawLine(QPointF(16, y-6), QPointF(16, y+6))
                elif name == "sidebarNewChat":
                    frame = QPainterPath()
                    frame.moveTo(22, y+1)
                    frame.lineTo(22, y+5)
                    frame.quadTo(22, y+7, 20, y+7)
                    frame.lineTo(11, y+7)
                    frame.quadTo(9, y+7, 9, y+5)
                    frame.lineTo(9, y-5)
                    frame.quadTo(9, y-7, 11, y-7)
                    frame.lineTo(16, y-7)
                    painter.drawPath(frame)
                    pencil = QPainterPath()
                    pencil.moveTo(14, y+2)
                    pencil.lineTo(15, y-2)
                    pencil.lineTo(23, y-10)
                    pencil.lineTo(26, y-7)
                    pencil.lineTo(18, y+1)
                    pencil.closeSubpath()
                    painter.drawPath(pencil)
                elif name == "projectButton":
                    painter.drawRoundedRect(QRectF(9, y-5, 16, 12), 2, 2)
                    painter.drawLine(QPointF(10, y-7), QPointF(16, y-7))
                    painter.drawLine(QPointF(16, y-7), QPointF(18, y-5))
                elif name == "sidebarUtility":
                    # This icon-only button has no trailing text inset. Draw
                    # the plus around its geometric centre, independent of
                    # font side bearings and baseline metrics.
                    pen = painter.pen()
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    center = QRectF(self.rect()).center()
                    painter.drawLine(center+QPointF(-5, 0), center+QPointF(5, 0))
                    painter.drawLine(center+QPointF(0, -5), center+QPointF(0, 5))
                    return
                painter.setFont(self.font())
                inset = 35 if name != "sidebarUtility" else 0
                text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight,
                                                       self.width()-inset-6)
                painter.drawText(QRectF(inset, 0, self.width()-inset-6, self.height()),
                                 Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignLeft
                                 if inset else Qt.AlignmentFlag.AlignHCenter), text)
                return
            elif name == "newChat":
                area = QRectF(self.rect()).adjusted(1, 1, -1, -1)
                painter.setPen(QPen(theme.color(126, 169, 214, 145 if self.underMouse() else 70), 1))
                painter.setBrush(theme.color(246, 251, 255, 188 if self.underMouse() else 115))
                painter.drawRoundedRect(area, 10, 10)
            elif name not in {"projectButton", "attachmentRemove"}:
                radius = 19 if name == "addAttachment" else 12
                paint_lens(painter, self.rect(), radius, strength=1.12 if self.underMouse() else .8)
            painter.setFont(self.font())
            painter.setPen(theme.color("#ffffff" if name == "send" else typography.MUTED if not self.isEnabled() else "#23456a" if name == "newChat" else typography.INK))
            if name == "projectButton":
                inset = 39 if self.property("sidebarProject") else 0
                text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width()-inset-12)
                painter.drawText(QRectF(inset, 0, self.width()-inset-12, self.height()),
                                 Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
            else:
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter, self.text())


def button(text, callback, name="", width=None):
    item = LiquidButton(text)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    if name:
        item.setObjectName(name)
    if width:
        item.setFixedWidth(width)
    item.clicked.connect(callback)
    return item


def flat_button(text, callback, name, *, size=None):
    """顶栏用的扁平按钮（普通 QPushButton）。

    顶栏是不透明实体条：``LiquidButton`` 那套 paint_lens 玻璃透镜压上去会显脏，
    所以这里交给样式表画（描边胶囊 / 悬停块），主题切换由 ``style_widget`` 负责。
    """
    item = QPushButton(text)
    item.setObjectName(name)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    item.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    if size is not None:
        item.setFixedSize(size, size)
    if callback is not None:
        item.clicked.connect(callback)
    return item


class GlassChoiceRow(QPushButton):
    def __init__(self, popup, index, title, description, icon=""):
        super().__init__(popup)
        self.popup, self.index = popup, index
        self.title, self.description = title, description
        self.icon = icon
        self.setFixedHeight(52 if description else 36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setToolTip(title)
        self.clicked.connect(lambda: popup.choose(index))

    def paintEvent(self, event):
        with theme.light_surface(), QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            selected = self.popup.selector.currentIndex() == self.index
            if selected or self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#edf0f4" if self.underMouse() or self.hasFocus() else "#f4f5f7"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 8, 8)
            # 强调色只留给「完全访问权限」这一档（高风险提示）：选中它整行走橙色，
            # 其余档位无论是否选中一律普通黑，选中与否只靠右侧的勾选标记区分。
            selected = self.popup.selector.currentIndex() == self.index
            highlight = selected and self.popup.selector.itemData(self.index) == "bypassPermissions"
            accent = theme.color(theme.accent()) if highlight else theme.color(typography.INK)
            title_color = accent
            body_color = accent
            left = 10
            if self.icon:
                painter.drawPixmap(left + 1, 7 if self.description else (self.height()-18)//2,
                                   permission_icon(self.icon,
                                                   theme.accent() if highlight else typography.INK,
                                                   dpr=self.devicePixelRatioF()))
                left += 24
            painter.setFont(SilverDesktopApp._text_font(14))
            painter.setPen(title_color)
            painter.drawText(QRectF(left, 4 if self.description else 0, self.width()-left-33, 24 if self.description else self.height()), Qt.AlignmentFlag.AlignVCenter, self.title)
            if self.description:
                painter.setFont(SilverDesktopApp._text_font(12))
                painter.setPen(body_color)
                # 说明与图标左缘对齐，不缩进到标题那一列（参考图就是这个排布），
                # 顺带把整行宽度都让给长句，避免「可不受限制地访问…」被截断。
                painter.drawText(QRectF(10, 28, self.width()-20, 18), Qt.AlignmentFlag.AlignVCenter, self.description)
            if selected:
                x, y = self.width()-22, 18 if self.description else self.height()/2
                painter.setPen(QPen(accent, 1.5))
                painter.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
                painter.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_Escape}:
            self.popup.keyPressEvent(event)
        elif event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.popup.choose(self.index)
        else:
            super().keyPressEvent(event)


class GlassPopup(WhitePopup):
    def mousePressEvent(self, event):
        trigger = self.parentWidget()
        if event.button() == Qt.MouseButton.LeftButton \
                and not self.rect().contains(event.position().toPoint()) \
                and isinstance(trigger, QPushButton) \
                and trigger.rect().contains(trigger.mapFromGlobal(event.globalPosition().toPoint())):
            # Qt closes popups before replaying outside presses. Don't replay
            # this press onto the trigger, which would immediately reopen it.
            self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        super().mousePressEvent(event)


class GlassChoicePopup(GlassPopup):
    def __init__(self, selector):
        super().__init__(selector, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.selector = selector
        self.setFont(text_font(14))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+6, POPUP_MARGIN+7, POPUP_MARGIN+6, POPUP_MARGIN+6)
        layout.setSpacing(5)
        heading = label(selector.heading, "muted")
        heading.setContentsMargins(10, 0, 0, 0)
        theme.style_widget(heading, f"color:{POPUP_MUTED}; font-size:12px;", light=True)
        layout.addWidget(heading)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        choices = QVBoxLayout(content)
        choices.setContentsMargins(0, 0, 0, 0)
        choices.setSpacing(3)
        self.rows = []
        for index, (title, _data, description, icon, _short) in enumerate(selector.items):
            row = GlassChoiceRow(self, index, title, description, icon)
            self.rows.append(row)
            choices.addWidget(row)
        self.scroll.setWidget(content)
        content.setAutoFillBackground(False)
        row_height = sum(row.height() for row in self.rows)+3*max(0, len(self.rows)-1)
        self.scroll.setFixedHeight(min(330, row_height))
        layout.addWidget(self.scroll)
        self.setFixedWidth(300 if selector.heading == "工具权限" else 260)
        self.adjustSize()

    def showEvent(self, event):
        super().showEvent(event)
        if self.rows:
            self.rows[max(0, self.selector.currentIndex())].setFocus()

    def choose(self, index):
        self.selector.setCurrentIndex(index)
        self.close()
        self.selector.setFocus()

    def keyPressEvent(self, event):
        current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), max(0, self.selector.currentIndex()))
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            self.selector.setFocus()
            return
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            target = 0 if event.key() == Qt.Key.Key_Home else len(self.rows)-1 if event.key() == Qt.Key.Key_End else (current+(1 if event.key() == Qt.Key.Key_Down else -1)) % len(self.rows)
            self.rows[target].setFocus()
            self.scroll.ensureWidgetVisible(self.rows[target])
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        if self.selector.popup is self:
            self.selector.popup = None
            self.selector._set_popup_open(False)
        super().closeEvent(event)


class GlassAddRow(QPushButton):
    def __init__(self, icon, title, english, detail, callback, parent):
        super().__init__(parent)
        self.title, self.english, self.detail = title, english, detail
        self.setIcon(QIcon(str(Path(__file__).parent / "assets" / f"add-{icon}.svg")))
        self.setFixedHeight(49)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.clicked.connect(lambda: parent.choose(callback))

    def paintEvent(self, event):
        with theme.light_surface(), QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#f0f2f5"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 11, 11)
            painter.drawPixmap(QRect(13, 15, 19, 19), self.icon().pixmap(19, 19))
            title_font = text_font(16)
            painter.setFont(title_font)
            painter.setPen(theme.color(typography.INK))
            painter.drawText(QRectF(42, 0, self.width()-54, self.height()), Qt.AlignmentFlag.AlignVCenter, self.title)
            title_width = painter.fontMetrics().horizontalAdvance(self.title)
            painter.setFont(text_font(13))
            painter.setPen(theme.color(typography.MUTED))
            painter.drawText(QRectF(50+title_width, 0, 110, self.height()), Qt.AlignmentFlag.AlignVCenter, self.english)
            if self.detail:
                painter.drawText(QRectF(self.width()-365, 0, 350, self.height()),
                                 Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self.detail)


class GlassAddPopup(GlassPopup):
    def __init__(self, owner, actions, width, heading="添加"):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setFixedWidth(width)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+7, POPUP_MARGIN+8, POPUP_MARGIN+7, POPUP_MARGIN+8)
        layout.setSpacing(2)
        heading_label = label(heading, "muted")
        heading_label.setContentsMargins(12, 0, 0, 0)
        theme.style_widget(heading_label, f"color:{POPUP_MUTED}; font-size:13px;", light=True)
        heading_label.setFixedHeight(29)
        layout.addWidget(heading_label)
        self.rows = []
        for icon, title, english, detail, callback in actions:
            row = GlassAddRow(icon, title, english, detail, callback, self)
            layout.addWidget(row)
            self.rows.append(row)
        self.setFixedHeight(2*POPUP_MARGIN + 16 + 29 + len(self.rows)*49 + max(0, len(self.rows)-1)*2)

    def showEvent(self, event):
        super().showEvent(event)
        if self.rows:
            self.rows[0].setFocus()

    def choose(self, callback):
        self.close()
        callback()

    def closeEvent(self, event):
        owner = self.parentWidget().window()
        if getattr(owner, "_add_menu", None) is self:
            owner._add_menu = None
        super().closeEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down}:
            current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), 0)
            self.rows[(current + (1 if event.key() == Qt.Key.Key_Down else -1)) % len(self.rows)].setFocus()
            event.accept()
            return
        super().keyPressEvent(event)


class GlassSessionPopup(GlassAddPopup):
    def __init__(self, owner, actions):
        GlassPopup.__init__(self, owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setFixedWidth(236)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+6, POPUP_MARGIN+6, POPUP_MARGIN+6, POPUP_MARGIN+6)
        layout.setSpacing(3)
        self.rows = []
        for title, callback in actions:
            if title is None:
                rule = QFrame(self)
                rule.setFixedHeight(1)
                theme.style_widget(rule, f"background: {POPUP_RULE}; border: none;", light=True)
                layout.addWidget(rule)
                continue
            row = QPushButton(title, self)
            row.setFixedHeight(37)
            row.setFont(text_font(15))
            row.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(row, MENU_ROW_STYLE, light=True)
            row.clicked.connect(lambda _checked=False, fn=callback: self.choose(fn))
            layout.addWidget(row)
            self.rows.append(row)
        self.adjustSize()


class GlassSelector(QPushButton):
    currentIndexChanged = Signal(int)

    def __init__(self, heading):
        super().__init__()
        self.heading = heading
        self.hover_tip = {
            "工具权限": "更改权限",
            "选择模型": "更改模型",
            "能力模式": "更改能力模式",
        }.get(heading, heading)
        self.items = []
        self._current = -1
        self._icon = ""
        self.popup = None
        self._arrow_angle = 0.0
        self._arrow_animation = QPropertyAnimation(self, b"arrowAngle", self)
        self._arrow_animation.setDuration(180)
        self._arrow_animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.setFixedHeight(32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(heading)
        # 气泡固定在胶囊**正上方**（用户给的参考图四）。不写这一句的话走默认规则
        # （下半部弹上方），结果是同一件事——但显式声明让"这个组件固定在哪儿"变成
        # 代码里读得出来的事实，而不是靠锚点位置倒推出来的巧合。
        self.setProperty(TIP_SIDE_PROPERTY, "above")
        self.clicked.connect(self.showPopup)

    def addItem(self, title, data=None, description="", icon="", short=""):
        """登记一个候选项。`short` 是折叠态胶囊上的短名，缺省与标题相同。"""
        self.items.append((title, data, description, icon, short or title))
        if self._current < 0:
            self.setCurrentIndex(0)

    def count(self):
        return len(self.items)

    def currentIndex(self):
        return self._current

    def currentData(self):
        return self.items[self._current][1] if self._current >= 0 else None

    def itemData(self, index):
        return self.items[index][1]

    def clear(self):
        """Drop every item so the selector can be refilled.

        Used when the workspace changes and the provider list is rebuilt.
        """
        if self.popup is not None:
            self.popup.close()
            self.popup = None
        self.items.clear()
        self._current = -1
        self._icon = ""
        self.setText("")
        self.setToolTip("")
        self.updateGeometry()
        self.update()

    def setCurrentIndex(self, index):
        if not 0 <= index < len(self.items) or index == self._current:
            return
        self._current = index
        title, _data, description, icon, short = self.items[index]
        self._icon = icon
        self.setText(short)
        self.setToolTip(self.hover_tip)
        self.updateGeometry()
        self.update()
        self.currentIndexChanged.emit(index)

    def sizeHint(self):
        # 带图标时左侧要多留图标与间距；箭头那侧本来就含在余量里。
        extra = 66 if self._icon else 44
        if self.property("composerFlat"):
            extra = 34 if self.property("hideArrow") else 54 if self.property("modelSelector") else 38
        return QSize(min(300, max(85, self.fontMetrics().horizontalAdvance(self.text())+extra)), 30)

    @Property(float)
    def arrowAngle(self):
        return self._arrow_angle

    @arrowAngle.setter
    def arrowAngle(self, angle):
        self._arrow_angle = angle
        self.update()

    def _set_popup_open(self, is_open):
        self._arrow_animation.stop()
        self._arrow_animation.setStartValue(self._arrow_angle)
        self._arrow_animation.setEndValue(180.0 if is_open else 0.0)
        self._arrow_animation.start()

    def paintEvent(self, event):
        """composer 里的选择器画在白卡上，墨色要按浅色档取。

        `composerFlat` 只有 composer 里那三个选择器（权限 / 模型 / 能力）会设，
        所以它同时就是"在白底上画"的标志——不用再额外挂一个属性。
        """
        if self.property("composerFlat"):
            with theme.light_surface():
                self._paint_selector(event)
            return
        self._paint_selector(event)

    def _paint_selector(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            flat = bool(self.property("composerFlat"))
            if not flat:
                paint_lens(painter, self.rect(), 10, strength=1.08 if self.underMouse() else .94,
                           hover=self.hasFocus())
            elif self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.color(237, 240, 244, 170))
                painter.drawRoundedRect(QRectF(self.rect()), 7, 7)
            # 带图标的选择器（权限档位）只在「完全访问权限」档走强调色，与弹层规则一致；
            # 其余档位普通黑，避免用户误以为橙=选中态。
            # 回复期间禁用切换仅锁定操作，当前权限档位的强调色仍需保留。
            accent = self.currentData() == "bypassPermissions"
            left = 6 if flat else 12
            if self._icon:
                painter.drawPixmap(left, (self.height()-16)//2,
                                   permission_icon(self._icon, theme.accent() if accent else typography.MUTED, 16,
                                                   dpr=self.devicePixelRatioF()))
                left += 22
            elif self.property("modelSelector"):
                bolt = QPainterPath()
                center = self.height()/2
                bolt.moveTo(left+9, center-6)
                bolt.lineTo(left+3, center+1)
                bolt.lineTo(left+8, center+1)
                bolt.lineTo(left+6, center+7)
                bolt.lineTo(left+14, center-1)
                bolt.lineTo(left+9, center-1)
                bolt.closeSubpath()
                painter.fillPath(bolt, theme.color(typography.INK if self.isEnabled() else typography.MUTED))
                left += 22
            painter.setFont(SilverDesktopApp._text_font(14))
            painter.setPen(theme.color(theme.accent() if accent else typography.INK if self.isEnabled() else typography.MUTED))
            trailing = 6 if self.property("hideArrow") else 24
            text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width()-left-trailing)
            painter.drawText(QRectF(left, 0, self.width()-left-trailing, self.height()), Qt.AlignmentFlag.AlignVCenter, text)
            if self.property("hideArrow"):
                return
            painter.setPen(QPen(theme.color(typography.MUTED), 1.1))
            x, y = self.width()-15, self.height()/2
            painter.translate(x, y)
            painter.rotate(self._arrow_angle)
            painter.translate(-x, -y)
            painter.drawLine(QPointF(x-3, y-1.5), QPointF(x, y+1.5))
            painter.drawLine(QPointF(x, y+1.5), QPointF(x+3, y-1.5))

    def showPopup(self):
        if not self.isEnabled() or not self.items:
            return
        if self.popup is not None:
            self.popup.close()
            return
        self.popup = GlassChoicePopup(self)
        anchor = self.mapToGlobal(QPoint(0, 0))
        available = self.screen().availableGeometry()
        x = anchor.x() if self.heading == "工具权限" else anchor.x()+self.width()-self.popup.width()
        x = max(available.left()+8, min(x, available.right()-self.popup.width()-8))
        y = anchor.y()-self.popup.height()-8
        if y < available.top()+8:
            y = anchor.y()+self.height()+8
        y = max(available.top()+8, min(y, available.bottom()-self.popup.height()-8))
        self.popup.move(x, y)
        self.popup.show()
        self._set_popup_open(True)

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.showPopup()
        else:
            super().keyPressEvent(event)

    def changeEvent(self, event):
        if not self.isEnabled() and self.popup is not None:
            self.popup.close()
        super().changeEvent(event)


class SessionList(QListWidget):
    menuRequested = Signal(QPoint)
    # 悬停到某一行 / 离开列表。信息卡由 `SidebarNavigation` 持有，列表只负责报告
    # "现在悬停的是哪一行、这一行在窗口里的位置"，至于卡片摆在哪由卡片自己算。
    rowHovered = Signal(object, QRect)
    hoverCleared = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        # 不按下鼠标也要收 MouseMove，否则悬停卡只在拖拽时才更新。
        self.viewport().setMouseTracking(True)

    def viewportEvent(self, event):
        kind = event.type()
        if kind == QEvent.Type.MouseMove:
            item = self.itemAt(event.position().toPoint())
            if item is None:
                self.hoverCleared.emit()
            else:
                row = self.visualItemRect(item)
                self.rowHovered.emit(item, QRect(self.viewport().mapTo(self.window(), row.topLeft()),
                                                 row.size()))
        elif kind == QEvent.Type.Leave:
            self.hoverCleared.emit()
        if (theme.is_dark() or self.property("compactConversation")) and event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            item = self.itemAt(event.position().toPoint())
            if item is not None and event.position().x() >= self.visualItemRect(item).right()-36:
                self.menuRequested.emit(event.position().toPoint())
                event.accept()
                return True
        if event.type() == QEvent.Type.ContextMenu:
            self.menuRequested.emit(event.pos())
            event.accept()
            return True
        return super().viewportEvent(event)


class PromptEdit(ChatPlainTextEdit):
    submitted = Signal()
    filesAttached = Signal(list)
    imageAttached = Signal(object)
    # 高度变了要通知外层重排：输入框是手动 setGeometry 定位的，
    # 自己长高不会自动把 composer 往上顶。
    heightChanged = Signal()

    # 单行时的高度，和改前的 `setFixedHeight(43)` 一致 —— 空态外观不能变。
    BASE_HEIGHT = 43
    # 最多长到这么多行，再多就交给滚动条。取 12 行是按参考界面（约 10 行仍完整可见）
    # 留一点余量；真正的上限还受窗口高度 45% 约束，小窗口不会把对话区挤没。
    MAX_VISIBLE_LINES = 12
    # composer 是恒白的卡，占位符在两种档位下都用这份浅灰——不跟 QSS 的 color 走。
    PLACEHOLDER_INK = QColor("#aeb2b8")

    def __init__(self, parent=None):
        super().__init__(parent)
        self._idle_placeholder = ""
        self._is_composing = False
        # Slash-command completion and prompt recall, wired by the window.
        self.completion_provider = None
        self.history: list[str] = []
        self._history_index = None
        self._history_draft = ""
        self._height = self.BASE_HEIGHT
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setFixedHeight(self._height)
        self.textChanged.connect(self._sync_placeholder)
        self.textChanged.connect(self.sync_height)
        # 自动换行折出来的行不会触发 textChanged，只会让文档尺寸变，得单独听。
        self.document().documentLayout().documentSizeChanged.connect(self.sync_height)
        QApplication.instance().installEventFilter(self)

    # ── 随内容长高 ────────────────────────────────────────────
    def _visual_line_count(self):
        """视觉行数——自动换行折出来的行也算，光数逻辑行会漏。"""
        count = 0
        block = self.document().firstBlock()
        while block.isValid():
            layout = block.layout()
            # 文档还没排过版时 layout 为 None，先按一行算，随后会再算一次。
            count += (layout.lineCount() if layout is not None else 0) or 1
            block = block.next()
        return max(1, count)

    def _max_height(self):
        pitch = self.fontMetrics().height()
        grown = self.BASE_HEIGHT + max(0, self.MAX_VISIBLE_LINES - 1) * pitch
        window = self.window()
        # 小窗口里不能让输入框把对话区挤没：最多占窗口高度的 45%。
        room = int((window.height() if window is not None else 0) * .45)
        return grown if room <= 0 else max(self.BASE_HEIGHT, min(grown, room))

    def target_height(self):
        pitch = self.fontMetrics().height()
        wanted = self.BASE_HEIGHT + max(0, self._visual_line_count() - 1) * pitch
        return max(self.BASE_HEIGHT, min(wanted, self._max_height()))

    def sync_height(self, *_):
        wanted = self.target_height()
        if wanted == self._height:
            return
        self._height = wanted
        self.setFixedHeight(wanted)
        self.heightChanged.emit()

    def resizeEvent(self, event):
        # 宽度变了，自动换行的折行数就变了，高度要跟着重算。
        super().resizeEvent(event)
        self.sync_height()

    def canInsertFromMimeData(self, source):
        return source.hasImage() or source.hasUrls() or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        if source.hasUrls():
            paths = [url.toLocalFile() for url in source.urls() if url.isLocalFile()]
            if paths:
                self.filesAttached.emit(paths)
                return
        if source.hasImage():
            self.imageAttached.emit(source.imageData())
            return
        super().insertFromMimeData(source)

    def dragEnterEvent(self, event):
        if self.canInsertFromMimeData(event.mimeData()):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasImage() or event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasImage() or event.mimeData().hasUrls():
            self.insertFromMimeData(event.mimeData())
            event.acceptProposedAction()
        else:
            super().dropEvent(event)

    def _restore_placeholder_palette(self):
        """白卡的占位色不跟 QSS 走：任何重磨（Polish / StyleChange）都会把
        PlaceholderText 冲成 QSS 的 color——深色档那就是浅墨，白底上直接看不见。
        自愈写在组件里（`event` 磨完调用），不依赖外部的调用顺序。"""
        palette = self.palette()
        if palette.color(QPalette.ColorRole.PlaceholderText) != self.PLACEHOLDER_INK:
            palette.setColor(QPalette.ColorRole.PlaceholderText, self.PLACEHOLDER_INK)
            self.setPalette(palette)

    def setPlaceholderText(self, text):
        self._idle_placeholder = text
        self._sync_placeholder()

    def _sync_placeholder(self):
        super().setPlaceholderText("" if self._is_composing or not self.document().isEmpty() else self._idle_placeholder)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._is_composing = False
        self._sync_placeholder()

    def eventFilter(self, watched, event):
        # Blank glass surfaces and labels do not normally take keyboard focus.
        # Clicking them must still stop the editor's blinking caret.
        if (event.type() == QEvent.Type.MouseButtonPress and self.hasFocus()
                and belongs_to(self.window(), watched)
                and watched is not self and not self.isAncestorOf(watched)):
            self.clearFocus()
        return super().eventFilter(watched, event)

    def inputMethodEvent(self, event):
        # IME preedit is not document text yet, but is already visible input.
        self._is_composing = bool(event.preeditString())
        if self._is_composing or event.commitString():
            super().setPlaceholderText("")
        super().inputMethodEvent(event)
        self._sync_placeholder()

    def event(self, event):
        # Tab never reaches keyPressEvent while tabChangesFocus is on, so the
        # slash-command completion has to happen here.
        if (event.type() == QEvent.Type.KeyPress
                and event.key() == Qt.Key.Key_Tab
                and not event.modifiers()
                and not self._is_composing
                and self._complete_command()):
            event.accept()
            return True
        result = super().event(event)
        if event.type() in {QEvent.Type.Polish, QEvent.Type.StyleChange}:
            # QSS 的 color 规则会在重磨时把 PlaceholderText 一并冲成前景色
            # （深色档=浅墨），白卡上就看不见了——磨完立刻改回来。
            self._restore_placeholder_palette()
        return result

    def keyPressEvent(self, event):
        if event.text() and event.text().isprintable():
            super().setPlaceholderText("")
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.submitted.emit()
            event.accept()
        elif event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and not self._navigate_history(event.key()):
            super().keyPressEvent(event)
        else:
            super().keyPressEvent(event)

    def _complete_command(self):
        """Tab completes the first matching slash command when one applies."""
        provider = self.completion_provider
        if provider is None:
            return False
        candidates = provider(self.toPlainText())
        if not candidates:
            return False
        self.setPlainText(f"/{candidates[0].name} ")
        self.moveCursor(self.textCursor().MoveOperation.End)
        return True

    def _navigate_history(self, key):
        """Up/Down recall previously sent prompts, like the terminal client."""
        history = list(self.history)
        if not history:
            return False
        if key == Qt.Key.Key_Up:
            if self._history_index is None:
                self._history_draft = self.toPlainText()
                self._history_index = len(history) - 1
            elif self._history_index > 0:
                self._history_index -= 1
            else:
                return True
        else:
            if self._history_index is None:
                return False
            if self._history_index >= len(history) - 1:
                self._history_index = None
                self.setPlainText(self._history_draft)
                self.moveCursor(self.textCursor().MoveOperation.End)
                return True
            self._history_index += 1
        self.setPlainText(history[self._history_index])
        self.moveCursor(self.textCursor().MoveOperation.End)
        return True


TOP_BAR_HEIGHT = 46
# Share a centered reading lane, with breathing room in windowed layouts.
COMPOSER_WIDTH = 920
COMPOSER_STAGE_RATIO = .68
COMPOSER_MIN_WIDTH = 560


class TopBar(QWidget):
    """各主题共用的顶部栏：面包屑、运行状态和窗口操作。

    有壁纸时先绘制同位置的背景，再叠主题底色，保持顶部与内容区的壁纸连续。
    同时负责拖动窗口和双击最大化。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(TOP_BAR_HEIGHT)
        self._init_busy_line()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.window().windowHandle().startSystemMove()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.window().toggle_maximized()

    # ---- 底部状态线（空闲=静态线；模型工作=橙黄色脉动）----------------

    # 静止色：深色档是暗金，浅色档是中性灰（与旧观感一致）
    _IDLE_DARK = QColor(181, 138, 23, 235)
    _IDLE_LIGHT = QColor(193, 198, 205)

    # 橙黄暖色色带，首尾同色以便无缝循环。
    _WORK_BAND = (
        (0.00, 245, 158, 11),
        (0.25, 255, 181, 46),
        (0.50, 250, 204, 21),
        (0.75, 255, 181, 46),
        (1.00, 245, 158, 11),
    )

    _PULSE_MS = 2600          # 一次呼吸的默认周期（心跳感，约 23 次/分）
    _HUE_LOOP = 2             # 色相在可视宽度内循环的圈数
    # 横向流动与呼吸共用同一个相位推进量，但走速不同：流走一整轮彩色
    # （色相循环一圈）需要 FLOW_RATIO 倍的呼吸周期。取 1.0 即"一呼一吸
    # 正好让暖色色带流过一轮"，节奏统一且不会快得晃眼。
    _FLOW_RATIO = 1.0

    def _init_busy_line(self):
        """初始化状态线的动画状态。默认静止，避免未工作时空烧 CPU。"""
        self._busy = False
        self._busy_phase = 0.0        # 0..1 呼吸相位
        self._busy_spread = 0.0       # 当前彩度（0=暗金 → 1=亮橙黄）
        self._busy_target_spread = 0.0
        self._pulse_ms = self._PULSE_MS   # 当前脉动周期（可随能力模式调整）
        self._timer = QTimer(self)
        self._timer.setInterval(16)   # ~60fps
        self._timer.timeout.connect(self._on_busy_tick)
        self._last_tick_ms = 0

    def set_busy(self, busy: bool) -> None:
        """模型是否处于工作状态。切到 True 启动动效，切回 False 平滑淡回静态线。"""
        busy = bool(busy)
        if busy == self._busy:
            return
        self._busy = busy
        self._busy_target_spread = 1.0 if busy else 0.0
        if busy and not self._timer.isActive():
            self._last_tick_ms = QDateTime.currentMSecsSinceEpoch()
            self._timer.start()
        self.update()

    def set_pulse_speed(self, pulse_ms: int) -> None:
        """调整脉动周期（毫秒）。越小越快。

        只改周期、不重置相位，所以切换档位时线上的呼吸是"继续往下走、
        只是变快/变慢"，不会突然跳一下。非法值（<=0）忽略。
        """
        try:
            pulse_ms = int(pulse_ms)
        except (TypeError, ValueError):
            return
        if pulse_ms <= 0 or pulse_ms == self._pulse_ms:
            return
        self._pulse_ms = pulse_ms

    def pulse_speed(self) -> int:
        """当前脉动周期（毫秒），供测试与外部读取。"""
        return self._pulse_ms

    def is_busy(self) -> bool:
        return self._busy

    def _on_busy_tick(self):
        """推进呼吸与流动。刻意挂在自己身上，窗口销毁随之停止，无需外部清理。"""
        now = QDateTime.currentMSecsSinceEpoch()
        dt = now - self._last_tick_ms
        self._last_tick_ms = now
        if dt <= 0:
            dt = self._timer.interval()
        # 相位推进：用真实时间差而不是"每帧加固定量"，掉帧时节奏不漂
        self._busy_phase = (self._busy_phase + dt / self._pulse_ms) % 1.0

        # 彩度指数缓动：淡入稍慢、淡出稍快
        k = 0.12 if self._busy_target_spread > self._busy_spread else 0.16
        self._busy_spread += (self._busy_target_spread - self._busy_spread) * k

        if not self._busy and self._busy_spread < 0.004:
            # 已经淡回静态线，停表省电
            self._busy_spread = 0.0
            self._timer.stop()
        self.update()

    @staticmethod
    def _breath_brightness(phase: float) -> float:
        """呼吸亮度曲线：0..1 的余弦，谷底仍保持可见。

        抽成静态方法是为了能被测试直接调用——否则测试只能照抄一遍公式，
        源码改了测试也不知道（那种测试等于没有）。
        """
        breath = 0.5 - 0.5 * math.cos(phase * 2 * math.pi)
        return 0.62 + 0.38 * breath

    @staticmethod
    def _work_color_at(t: float) -> tuple[int, int, int]:
        """在橙黄色带上按 t 取样（线性插值）。

        ``t`` 不加取模——1.0 必须落在色带**末尾那一档**（与 0.0 同色，
        靠色表本身闭环），这样"首尾闭合"才是色表真的做到了，而不是
        被取模掩盖。调用方自行传入想要的 t。
        """
        band = TopBar._WORK_BAND
        for i in range(len(band) - 1):
            p0, *c0 = band[i]
            p1, *c1 = band[i + 1]
            if p0 <= t <= p1:
                span = p1 - p0
                k = 0.0 if span <= 0 else (t - p0) / span
                return tuple(round(a + (b - a) * k) for a, b in zip(c0, c1))
        # 越界时退回端点，避免抛异常
        return band[-1][1:] if t >= band[-1][0] else band[0][1:]

    def _paint_busy_line(self, painter):
        """画底部状态线。

        静止时是一条朴素直线（旧观感，零开销）。
        工作时：底色已是静态线 → 再叠一层沿 x 走的橙黄渐变，整层带有
        呼吸亮度；最后把线两端用 alpha 渐隐掉，避免在窗口边缘被硬切。

        性能：不用定时器逐帧 setPen；颜色由静态色表线性插值算出，
        每帧只构造一个 QLinearGradient（几十个 stop），主线程压力极小。
        """
        y = self.height() - 0.75
        x0, x1 = 0.0, float(self.width())
        dark = theme.is_dark()
        spread = self._busy_spread

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        # ① 静态底线：始终画，颜色随工作态在"暗金 ↔ 更亮"之间平滑抬升
        base = QColor(self._IDLE_DARK if dark else self._IDLE_LIGHT)
        if spread > 0:
            base.setRed(min(255, round(base.red() + (255 - base.red()) * spread * 0.55)))
            base.setGreen(min(255, round(base.green() + (255 - base.green()) * spread * 0.35)))
        painter.setPen(QPen(base, 1.5))
        painter.drawLine(QPointF(x0, y), QPointF(x1, y))

        # ② 工作态：叠一层橙黄渐变 + 呼吸，并横向流动
        if spread > 0.004:
            brightness = self._breath_brightness(self._busy_phase)

            grad = QLinearGradient(x0, 0.0, x1, 0.0)
            # 相位驱动的横向偏移：让暖色色带缓慢流动，不带出可见接缝。
            # 速度与呼吸同源（都吃 _busy_phase）→ 换档时波形与呼吸一起变，
            # 不会出现"呼吸快了、流动还是原速"的割裂。
            drift = (self._busy_phase / self._FLOW_RATIO) % 1.0
            n = 32
            for i in range(n + 1):
                k = i / n
                # 染色时按周期取模：色带首尾同色，循环处无缝
                r, g, b = self._work_color_at((k * self._HUE_LOOP + drift) % 1.0)
                # 沿 x 的两端渐隐（各占 14%）：线在窗口边缘自然收进去，
                # 而不是被硬切成一条彩带。
                ramp = 0.14
                edge = max(0.0, min(1.0, k / ramp, (1.0 - k) / ramp))
                edge = edge * edge * (3 - 2 * edge)   # smoothstep，收得更柔
                a = int(255 * spread * brightness * edge)
                grad.setColorAt(k, QColor(r, g, b, a))

            # 柔光垫底：1.5px 的线承载渐变偏窄，先画一道更宽更淡的同色带，
            # 让颜色"溢"出来一点；线本身保持 2px，位置与指向不受影响。
            painter.setPen(QPen(QBrush(grad), 5.0))
            painter.drawLine(QPointF(x0, y), QPointF(x1, y))
            painter.setPen(QPen(QBrush(grad), 2.0))
            painter.drawLine(QPointF(x0, y), QPointF(x1, y))

        painter.restore()

    def paintEvent(self, event):
        window = self.window()
        with QPainter(self) as painter:
            window_path = getattr(window, "_window_path", None)
            if callable(window_path):
                # 窗口是圆角的。不按窗口外形裁，顶栏会把自己的直角盖上去，
                # 窗口左上/右上就出现两个方角。
                origin = self.mapTo(window, QPoint(0, 0))
                clip = window_path().translated(-origin.x(), -origin.y())
                bounds = QPainterPath()
                bounds.addRect(QRectF(self.rect()))
                painter.setClipPath(clip.intersected(bounds))
            has_wallpaper = not window._background_pixmap.isNull()
            if has_wallpaper:
                painter.save()
                origin = self.mapTo(window, QPoint(0, 0))
                painter.translate(-origin.x(), -origin.y())
                window._paint_background_image(painter)
                painter.restore()
            painter.fillRect(self.rect(), QColor(6, 13, 29, 228) if theme.is_dark()
                             else QColor(250, 250, 250, 228 if has_wallpaper else 255))
            self._paint_busy_line(painter)


def _diff_counts(before: str, after: str) -> tuple[int, int]:
    """(+added, -removed) line counts between two file revisions."""
    added = removed = 0
    for line in difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm=""):
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


# 对话框与可视区域边缘之间保留的呼吸距离。钳制尺寸和回拉位置共用这一个数，
# 表单窗按内容开窗时也取它，免得几处各写一个魔法数再各自漂移。
DIALOG_EDGE = 24


def visible_dialog_area(dialog: QDialog) -> QRect | None:
    """对话框应当完整落在其中的可视矩形。

    取**屏幕可用区域**（已扣除任务栏 / 程序坞）与**父窗口矩形**的交集：

    - 只看屏幕，窗口化运行时会话框会浮到应用窗口之外——用户视角就是
      "弹窗越出了软件界面"；
    - 只看父窗口，主窗被拖出屏幕或最小化时交集会退化，所以父窗不可见
      （尚未显示 / 最小化 / 无父）时退回屏幕可用区域。

    主窗最大化时两者的交集≈屏幕可用区域，与只看屏幕等价。
    """
    screen = dialog.screen() or QApplication.primaryScreen()
    if screen is None:
        return None
    bounds = screen.availableGeometry()
    parent = dialog.parentWidget()
    window = parent.window() if parent is not None else None
    if window is not None and window is not dialog and window.isVisible():
        clipped = bounds.intersected(window.frameGeometry())
        if not clipped.isEmpty():
            return clipped
    return bounds


def fit_dialog_to_screen(dialog: QDialog, *, edge: int = DIALOG_EDGE) -> None:
    """把对话框钳进 :func:`visible_dialog_area`：尺寸封顶 + 位置回拉。

    这是所有 `GlassDialog` 的兜底闸门，而不是某一个窗的补丁。无边框 + 半透明
    的对话框不受窗口管理器的边界约束，任何"内容长高、顶层窗按 sizeHint 自动
    长高"的布局变化（展开「高级选项」、多一条校验提示、换个更大的字体）都可能
    把窗口顶出可用区域——用户看到的则是底部按钮被任务栏吞掉、点不到。所以窗口
    本体永远不许越界；内容装不下由内容自己负责（QScrollArea 滚动条）。

    先 `setMaximumSize` 再钳当前尺寸：布局后续再触发自动长高时，Qt 会在
    maximumSize 处收住，而不是每次布局变化都靠这里再拦一遍。下限取布局自己的
    `minimumSizeHint`（再小的屏幕也写不进更小），且封顶不超过可视区域，避免
    上下限打架时 Qt 反向放宽。
    """
    area = visible_dialog_area(dialog)
    if area is None:
        return
    floor = dialog.minimumSizeHint()
    max_w = max(min(floor.width(), area.width()), area.width() - 2 * edge)
    max_h = max(min(floor.height(), area.height()), area.height() - 2 * edge)
    dialog.setMaximumSize(max_w, max_h)
    shrunken = dialog.size().boundedTo(QSize(max_w, max_h))
    if shrunken != dialog.size():
        dialog.resize(shrunken)
    if not dialog.isVisible():
        # 隐藏时的 move() 会把 WA_Moved 置位，顶掉 QDialog 自己的居中逻辑；
        # 位置回拉留到显示之后（showEvent / resizeEvent）。
        return
    left, top = area.left() + edge, area.top() + edge
    right = max(left, area.right() + 1 - dialog.width() - edge)
    bottom = max(top, area.bottom() + 1 - dialog.height() - edge)
    position = QPoint(min(max(dialog.x(), left), right), min(max(dialog.y(), top), bottom))
    if position != dialog.pos():
        dialog.move(position)


class GlassDialog(QDialog):
    """Frameless glass dialog.

    ``acrylic=False`` keeps the frosted look but drops the native DWM backdrop:
    dialogs opened as their own window occasionally composite blank with
    acrylic on, so anything content-heavy draws an opaque glass fill instead.

    无论哪种填色，窗口区域都必须在**尺寸变化时**重做一次。第一次裁剪发生在
    `showEvent`，而那一刻布局还没把对话框撑到最终大小——按当时（只有几十像素高）
    的窗口矩形算出的区域会把对话框永久裁成顶部一条边，看起来就是"点了没反应、
    出来一块空白且卡住"的模态框。主窗口早就在 `resizeEvent` 里补了这一步，
    对话框此前漏了。

    还要注意原生窗口矩形比 Qt 的 `size()` **晚一拍**：布局把对话框撑大的那一刻，
    `GetWindowRect` 读到的仍是旧尺寸，所以 `resizeEvent` 里直接裁依然会裁小。
    这里把重裁丢到下一轮事件循环，等平台窗口真的改完尺寸再算。
    """

    def __init__(self, parent=None, *, acrylic=True):
        super().__init__(parent)
        self._acrylic = acrylic
        self._reclip_timer = None
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        theme.style_widget(self, STYLE)

    def showEvent(self, event):
        super().showEvent(event)
        # 先钳几何再裁圆角：区域裁剪按最终窗口矩形算，晚一拍又得重裁一次。
        fit_dialog_to_screen(self)
        if self._acrylic:
            apply_acrylic(self)
        clip_native_glass(self, 18)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 布局让窗口自己长高时（展开折叠区、插入错误行）也收敛一次：maximumSize
        # 只封尺寸，位置不回拉的话，向下生长的底边照样会推出可用区域。
        fit_dialog_to_screen(self)
        if self._reclip_timer is None:
            # 定时器挂成对话框的子对象：对话框先销毁时它一起走，不会留下悬空回调。
            self._reclip_timer = QTimer(self)
            self._reclip_timer.setSingleShot(True)
            self._reclip_timer.setInterval(0)
            self._reclip_timer.timeout.connect(lambda: clip_native_glass(self, 18))
        self._reclip_timer.start()

    def paintEvent(self, event):
        if self.property("_codepulseSettingsRoot"):
            from .desktop_settings_style import palette
            colors = palette()
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setBrush(QColor(colors["shell"]))
                painter.setPen(QPen(QColor(colors["border"]), 1))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 18, 18)
            return
        # Other explicitly light dialog surfaces retain their own contract.
        lens = theme.light_surface() if self.property("lightIsland") else nullcontext()
        with lens, QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            fill = theme.color(245, 247, 249, 115) if self._acrylic else theme.color(246, 248, 251, 250)
            painter.setBrush(fill)
            painter.setPen(QPen(theme.color(255, 255, 255, 195), 1))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 18, 18)


def belongs_to(window: QWidget, watched) -> bool:
    """`watched` 是否属于 `window` 这棵控件树。

    不要用 `watched.window() is window`：桌面端有自定义控件自己挂了
    `self.window = <宿主>` 属性（设置对话框，历史上还有
    ContextRing），把 `QWidget.window()` 这个方法整个遮蔽掉。事件一旦落在
    这类控件上，那个表达式就会抛 `TypeError`——Qt 只打印一行
    "Error calling Python override" 然后照常继续，问题不会崩，只会变噪音。
    """
    if not isinstance(watched, QWidget):
        return False
    return watched is window or window.isAncestorOf(watched)


# 「最近」列表是跨项目的：条目的 UserRole 仍放 session_id（老测试与别的消费方都
# 认它），项目路径放在这个扩展 role 上，点击/重命名/删除时才知道去哪个项目找文件。
class SilverDesktopApp(SessionHost, TurnRunner, QWidget):
    """玻璃桌面客户端。

    请求生命周期（worker 线程 / 共享事件循环 / 落盘）来自 `TurnRunner` —— 它是
    与 GUI 无关的 mixin，属性契约写在 `desktop_loop` 的模块 docstring 里。以前
    这些方法是靠类属性别名从 tkinter 版 `DesktopApp` 借来的，等于把 QWidget 当
    tk 宿主用；现在 tkinter 层已经删掉，界面只依赖这一个显式基类。
    """

    @staticmethod
    def _general_chat_project():
        return Path.home() / ".codepulse" / "chats"

    @property
    def selected_project(self):
        return None if self.project == self._general_project else self.project

    def __init__(self, project: Path):
        super().__init__()
        load_user_fonts()
        configure_tooltips()
        self.setFont(text_font(typography.UI_SIZE))
        self.project = project.resolve()
        # 桌面端是本进程的客户端作用域：会话写进 `sessions/desktop/`，终端在同一个
        # 项目里的记录不会出现在侧栏「最近」里（反之亦然）。必须早于
        # `SessionController`——它构造 `SessionRuntime` 时就会用到会话目录。
        from . import sessions as session_store
        session_store.set_client(session_store.CLIENT_DESKTOP)
        self.session_controller = SessionController(self.project)
        self._settings = self._make_settings()
        self._appearance_preview = None
        self._appearance_controller = None
        self._rendered_theme = None
        self._general_project = self._general_chat_project().resolve()
        self.project_registry = ProjectRegistry(self._settings, self.project, general_project=self._general_project)
        self.project_paths = self.project_registry.paths
        self._project_backends = {}
        # 记住"我读到的是哪一版档案"。关闭时只写回几何/上次项目这类
        # 便利状态；若期间别的进程写过同一份档案，就跳过写回，别用旧快照
        # 覆盖新值（多窗口场景下界面"被回退到旧版本"的根因）。
        from .desktop_settings import profile_stamp
        self._profile_stamp = profile_stamp(self._settings)
        from .desktop_background_state import read_background_state
        for name, value in read_background_state(self._settings).items():
            setattr(self, name, value)
        self._background_pixmap = self._read_background(self.background_image_path, quiet=True)
        self._background_scaled = QPixmap()
        self._background_cache_key = None
        self._remember_geometry = False
        self.goal_text = str(self._settings.value(self._goal_key(self.project), ""))
        # Command framework: handlers run off the Qt thread and answer through
        # the same queue the model worker uses.
        self.command_registry = new_desktop_registry()
        self.command_ui = DesktopCommandUI(self)
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_write_tokens = 0
        self.tool_count = 7
        self.mcp_summary = []
        # MCP 信任库的位置：None 表示用默认的 ~/.codepulse/mcp_trust.yaml。
        # 可覆盖是为了测试不去污染用户真实的信任库。
        self.mcp_trust_path = None
        # 用户级（全局）模型配置的位置：None 表示用默认的 ~/.codepulse/config.yaml。
        # 项目没有自己的 .codepulse/config.yaml 时就继承它。可覆盖，同样是为了测试
        # 不去读用户真实的全局配置。
        self.user_config_path = None
        self.session_query = ""
        self._reset_session_resources()
        self.plan_mode = False
        self._initial_project = self.project
        self._attached_files = {}
        self._attached_images = {}
        self._turn_attachment_context = ""
        self._appearance_controller = AppearanceCoordinator.existing(self._settings)
        self._load_project_context()
        # 尽早定下主题：后面所有控件都是在构造时取色 / 套样式表的，
        # 放在这里它们才能一出生就是正确的档位（浅色档行为与改造前完全一致）。
        self._appearance_controller = AppearanceCoordinator.for_window(self._settings, self.preferences)
        self.preferences = merge_appearance(self.preferences, self._appearance_controller.committed)
        theme.set_theme(self._appearance_controller.effective.theme)
        # 「跟随系统」得真跟着系统动：`resolve()` 只在被问的时候读一次系统配色，
        # 系统在应用运行期间切深浅色它是不知道的。这里挂一次监听补上——
        # `_on_system_scheme_changed` 里会先看档位，显式选了浅/深的用户意图优先。
        # 老版本 Qt 拿不到这个信号时返回 None，静默退化回"启动时读一次"。
        self._system_scheme_signal = theme.system_scheme_changed()
        if self._system_scheme_signal is not None:
            self._system_scheme_signal.connect(self._on_system_scheme_changed)
        self.permission_mode = "default"
        self.capability_mode = CAPABILITY_DEFAULT
        self.conversation = Conversation()
        self.session_id = None
        # 真实状态存在 _busy；对外仍是 self.busy（property 会在赋值时
        # 把状态同步到底部状态线）。
        self._busy = False
        self._cancel_requested = threading.Event()
        self.loop = self.task = self.agent = None
        self.messages = events.EventQueue(lambda: self.session_controller.identity)
        self.conversation_view = DesktopConversationView(self, dialog_factory=GlassDialog,
            session_popup_factory=GlassSessionPopup, button_factory=button, label_factory=label)
        # 会话级 Hook：被挂起等待判定的提交，以及正在飞的会话事件链任务。
        # 后者只在 worker 循环线程上读写（_schedule_hook_chain / _drain_hook_chains）。
        self._pending_prompt = None
        self._hook_chain_tasks = set()
        # 队员消息在 worker 线程上收，但"要不要开一轮"只有 GUI 线程说了算：
        # 忙的时候先攒在这里，等 finished 再一次性唤醒 Lead。
        self._pending_team_messages: list[str] = []
        self._settings_dialog = None
        self._settings_builder = None
        self.teams_dialog = None
        self._input_locked = False
        self._setup_skills()
        # Worktree 必须在子 Agent 之前：AgentTool 要拿到 worktree 管理器才能支持
        # isolation=worktree 的队员；团队又要拿到 AgentTool 才能起队员。
        self._setup_worktree()
        self._setup_subagents()
        self.permission_dialog = None
        self.showing_chat = False
        self._viewers = []
        self._started = time.monotonic()
        self._turn_started = self._started
        self._turn_stage = ""
        self._last_error = ""
        self._stopped = False
        self._editing_message = None
        self._edit_draft = ""
        self._edit_attachments = None
        self.acrylic_enabled = False
        rng = random.Random(20261010)
        self._stars = [(rng.random(), rng.random(), rng.uniform(.25, .6), rng.random()*math.tau) for _ in range(150)]
        self.setWindowTitle("CodePulse")
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowMinMaxButtonsHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumSize(940, 640)
        self.resize(1280, 820)
        theme.style_widget(self, STYLE)
        self._build()
        self.reference_chrome = ReferenceChrome(self)
        self.sidebar_navigation = SidebarNavigation(self)
        self._refresh_sessions()
        self._appearance_controller.attach(self)
        self._restore_preferences()
        self._drain_timer = QTimer(self)
        self._drain_timer.timeout.connect(self._drain)
        self._drain_timer.start(40)
        # 装饰性背景动画（流光 + 星点）只在该动的时候跑：空闲 6 秒后停掉定时器，
        # 否则静态界面永远以 ~6fps 全窗口重绘（背景图 + 渐变 + 150 个星点）。
        self._light_timer = QTimer(self)
        self._light_timer.timeout.connect(self._refresh_light)
        self._light_deadline = time.monotonic() + IDLE_ANIMATION_SECONDS
        self._light_timer.start(LIGHT_INTERVAL_MS)
        QShortcut(QKeySequence.StandardKey.New, self, activated=self.sidebar_navigation.new_chat)
        QApplication.instance().installEventFilter(self)
        self._restore_project_view()
        if (self._settings.value("chat/project_unselected", False, type=bool)
                or self.project_registry.is_removed(self.project)):
            self.clear_project_selection()

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        body = QWidget()
        outer.addWidget(body, 1)
        columns = QHBoxLayout(body)
        columns.setContentsMargins(0, 0, 0, 0)
        columns.setSpacing(0)
        self.navigation_splitter = NavigationSplitter(self._settings)
        columns.addWidget(self.navigation_splitter, 1)
        # 顶栏与聊天内容从导航侧栏右缘一直延伸到窗口右缘。
        self.right_column = QWidget()
        right = QVBoxLayout(self.right_column)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        self.topbar = TopBar(self.right_column)
        right.addWidget(self.topbar)
        # 偏好是在 topbar 之前恢复的，那会儿 _apply_pulse_speed 还没处可推；
        # 顶栏一建好就补一次，保证启动时脉动节奏就跟当前能力模式对上。
        self._apply_pulse_speed()
        top = QHBoxLayout(self.topbar)
        top.setContentsMargins(10, 0, 8, 0)
        top.setSpacing(6)
        self.side_toggle = flat_button("☰", self._toggle_sidebar, "topBarTool", size=30)
        self.side_toggle.setToolTip("切换侧栏")
        top.addWidget(self.side_toggle)
        self.crumb_project = label("", "crumbProject")
        self.crumb_project.setContentsMargins(4, 0, 0, 0)
        top.addWidget(self.crumb_project)
        top.addWidget(label("›", "crumbSep"))
        self.chat_title = label("新会话", "crumbTitle")
        self.chat_title.setTextFormat(Qt.TextFormat.PlainText)
        self.chat_title.setMinimumWidth(0)
        top.addWidget(self.chat_title)
        top.addWidget(label("›", "crumbSep"))
        self.crumb_dot = label("●", "crumbDot")
        self.crumb_dot.setContentsMargins(0, 0, 0, 1)
        self.crumb_dot.setToolTip("当前会话")
        top.addWidget(self.crumb_dot)
        top.addStretch(1)
        # 顶栏**右侧**动作区。（左侧的 ☰ 与面包屑不在这一组，保持原样。）
        # 原来这里还有一组三枚图标的胶囊（复制 / 回退 / 面板），按用户要求已移除；
        # 复制走消息悬停菜单，回退走变更卡片。
        self.share_button = flat_button("分享会话", self._share_menu, "topBarPill")
        self.share_button.setFixedHeight(30)
        self.share_button.setToolTip("分享会话")
        top.addWidget(self.share_button)
        self.spark_badge = flat_button("Spark", self._capability_menu_from_topbar, "sparkBadge")
        self.spark_badge.setFixedHeight(30)
        self.spark_badge.setToolTip("更改能力模式")
        top.addWidget(self.spark_badge)
        self.more_button = flat_button("", self._more_menu, "topBarCircle", size=30)
        self.more_button.setProperty("topIcon", "more")
        self.more_button.setToolTip("更多操作")
        top.addWidget(self.more_button)
        top.addSpacing(6)
        self.window_controls = QWidget()
        self.window_controls.setObjectName("windowControls")
        controls = QHBoxLayout(self.window_controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(2)
        self.min_button = flat_button("−", self.showMinimized, "windowButton")
        self.min_button.setProperty("windowAction", "minimize")
        self.max_button = flat_button("□", self.toggle_maximized, "windowButton")
        self.close_button = flat_button("×", self.close, "closeButton")
        for item, description in ((self.min_button, "最小化"), (self.max_button, "最大化 / 还原"), (self.close_button, "关闭")):
            item.setFixedSize(32, 30)
            item.setToolTip(description)
            item.setAccessibleName(description)
            controls.addWidget(item)
        top.addWidget(self.window_controls)
        # 侧栏与右侧列按插入顺序决定左右。
        self.side = LiquidPanel(radius=18, strength=.5)
        self.side.setObjectName("sidebar")
        self.right_column.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.navigation_splitter.addWidget(self.side)
        self.navigation_splitter.addWidget(self.right_column)
        side = QVBoxLayout(self.side)
        side.setContentsMargins(13, 12, 13, 16)
        side.setSpacing(5)
        brand = QHBoxLayout()
        brand.addWidget(label("CodePulse", "brand"))
        brand.addWidget(label("AGENT", "agentBadge"), alignment=Qt.AlignmentFlag.AlignVCenter)
        brand.addStretch()
        side.addLayout(brand)
        side.addSpacing(1)
        self.session_search = ChatLineEdit()
        self.session_search.setPlaceholderText("⌕  搜索会话…")
        self.session_search.setClearButtonEnabled(True)
        self.session_search.setFixedHeight(32)
        theme.style_widget(
            self.session_search,
            "QLineEdit { background: rgba(255,255,255,235); border: 1px solid rgba(168,175,184,210);"
            " border-radius: 10px; padding: 0 10px; color: #202124; font-size: 13px;"
            " selection-background-color: #b5c9df; }"
            "QLineEdit:focus { border-color: #76a9dd; background: rgba(255,255,255,240); }"
        )
        self.session_search.textChanged.connect(self._filter_sessions)
        side.addWidget(self.session_search)
        self.new_button = button("新聊天", self.new_chat, "sidebarNewChat")
        self.new_button.setFont(text_font(14))
        self.new_button.setFixedHeight(38)
        side.addWidget(self.new_button)
        # 这里原来还有一排侧栏导航按钮（聊天 / 项目文件 / 任务目标 / 计划模式 / 反馈）。
        # 它们构造完立刻 `hide()`，之后全项目再没有任何 `.show()` —— 纯死代码，
        # 连带 `_show_chat_nav()` 也永远不可达。功能入口都在别处：
        # 任务目标 / 计划模式 / 反馈走
        # composer 的「＋」菜单。**别再自动加回来。**
        side.addSpacing(18)
        workspace = QHBoxLayout()
        self.projects_heading = label("项目", "sideHeading")
        self.projects_heading.setContentsMargins(5, 0, 0, 0)
        workspace.addWidget(self.projects_heading)
        workspace.addStretch()
        workspace_add = button("＋", self.change_project, "sidebarUtility", width=28)
        workspace_add.setFixedHeight(28)
        workspace_add.setToolTip("打开项目文件夹")
        workspace.addWidget(workspace_add)
        side.addLayout(workspace)
        self.projects_scroll = QScrollArea()
        self.projects_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.projects_scroll.setWidgetResizable(True)
        self.projects_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        projects_content = QWidget()
        self.projects_layout = QVBoxLayout(projects_content)
        self.projects_layout.setContentsMargins(0, 0, 0, 0)
        self.projects_layout.setSpacing(4)
        self.projects_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.projects_scroll.setWidget(projects_content)
        side.addWidget(self.projects_scroll)
        self.project_buttons = {}
        self._refresh_projects()
        side.addSpacing(18)
        self.sessions_heading = label("最近", "sideHeading")
        self.sessions_heading.setContentsMargins(5, 0, 0, 5)
        side.addWidget(self.sessions_heading)
        self.sessions_box = SessionList()
        self.sessions_box.setObjectName("sessionList")
        self.sessions_box.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.sessions_box.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.sessions_box.itemClicked.connect(self._queue_selected_session)
        self.sessions_box.menuRequested.connect(self._show_session_menu)
        session_indent = QWidget()
        session_indent_row = QHBoxLayout(session_indent)
        session_indent_row.setContentsMargins(0, 0, 0, 0)
        session_indent_row.setSpacing(0)
        session_indent_row.addWidget(self.sessions_box)
        side.addWidget(session_indent, 1)
        footer = QHBoxLayout()
        footer.setSpacing(6)
        footer.addWidget(desktop_panels.mini_button("设置", self.open_settings, width=46))
        footer.addWidget(label(f"本地工作台  ·  v{__version__}", "muted"))
        footer.addStretch()
        side.addLayout(footer)

        self.main_panel = LiquidPanel()
        self.main_panel.setObjectName("mainGlass")
        content = QWidget()
        right.addWidget(content, 1)
        content_columns = QHBoxLayout(content)
        content_columns.setContentsMargins(0, 0, 0, 0)
        content_columns.setSpacing(0)
        self.workspace_column = QWidget()
        self.workspace_column.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        workspace_layout = QVBoxLayout(self.workspace_column)
        workspace_layout.setContentsMargins(0, 0, 0, 0)
        workspace_layout.setSpacing(0)
        self.workspace_splitter = WorkspaceSplitter(self)
        content_columns.addWidget(self.workspace_splitter, 1)
        self.workspace_splitter.addWidget(self.workspace_column)
        workspace_layout.addWidget(self.main_panel, 1)
        panel_layout = QHBoxLayout(self.main_panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.setSpacing(0)
        self.main_stack = QStackedWidget()
        panel_layout.addWidget(self.main_stack, 1)
        self.chat_panel = QWidget()
        self.main_stack.addWidget(self.chat_panel)
        main = QVBoxLayout(self.chat_panel)
        # 原来这里是 46：给原来的内嵌会话头部留位。
        # 头部已迁进顶栏，上边距收回到内容本身的留白。
        main.setContentsMargins(22, 0, 22, 0)
        main.setSpacing(0)
        self.stage = QWidget()
        main.addWidget(self.stage, 1)
        self.transcript = ChatTranscript(self.stage)
        self.transcript.editRequested.connect(self._edit_message)
        self.transcript.undoRequested.connect(self._undo_turn_changes)
        self.transcript.diffRequested.connect(self._show_turn_diff)
        self.transcript.hide()
        self.compose_group = QWidget(self.stage)
        self.compose_layout = QVBoxLayout(self.compose_group)
        self.compose_layout.setContentsMargins(0, 0, 0, 0)
        self.compose_layout.setSpacing(9)
        self.welcome = QWidget()
        hero = QHBoxLayout(self.welcome)
        hero.setContentsMargins(0, 0, 0, 21)
        hero.addStretch()
        # 欢迎语按时间段问候；letter-spacing 让大字不挤在一起。
        greeting = "早上好" if (hour := QTime.currentTime().hour()) < 12 else "下午好" if hour < 18 else "晚上好"
        hero_title = label(f"{greeting}，让我们向未知而行", "hero")
        hero.addWidget(hero_title)
        hero.addStretch()
        self.compose_layout.addWidget(self.welcome)
        self.attachment_strip = QWidget(self.compose_group)
        self.attachment_layout = QHBoxLayout(self.attachment_strip)
        self.attachment_layout.setContentsMargins(0, 0, 0, 0)
        self.attachment_layout.setSpacing(7)
        # 这里原来有个「当前工作文件夹」胶囊（`▱ 项目名 ×`），选中项目后出现在输入框里。
        # 输入框是"会被发给 agent 的内容"，而这个胶囊回显的是**系统已知**的信息，
        # 语义上像一份会被一起发出去的附件——用户报过这个问题。
        # 项目本来就已经显示在侧栏「项目」区和顶栏 crumb 上；换 / 取消项目在侧栏也有
        # 入口（「＋ 打开项目文件夹」、项目菜单里的「取消项目选择」）。**别再自动加回来。**
        self.file_chip_buttons = []
        self.attachment_layout.addStretch()
        self.composer = LiquidPanel(radius=24, strength=.8)
        self.composer.setObjectName("composer")
        self.compose_layout.addWidget(self.composer)
        composer_shadow = QGraphicsDropShadowEffect(self.composer)
        composer_shadow.setBlurRadius(20)
        composer_shadow.setColor(theme.color(24, 32, 42, 22))
        composer_shadow.setOffset(0, 2)
        self.composer.setGraphicsEffect(composer_shadow)
        compose = QVBoxLayout(self.composer)
        compose.setContentsMargins(16, 12, 14, 10)
        compose.setSpacing(7)
        self.edit_notice = QWidget()
        edit_row = QHBoxLayout(self.edit_notice)
        edit_row.setContentsMargins(0, 0, 0, 0)
        edit_row.addWidget(label("编辑消息", "muted"))
        edit_row.addStretch()
        self.cancel_edit_button = button("取消", lambda: self._cancel_message_edit())
        self.cancel_edit_button.setFixedHeight(26)
        edit_row.addWidget(self.cancel_edit_button)
        compose.addWidget(self.edit_notice)
        self.edit_notice.hide()
        compose.addWidget(self.attachment_strip)
        self.attachment_strip.hide()
        self.input = PromptEdit()
        self.input.setObjectName("promptInput")
        self.input.setFont(self._text_font())
        self._apply_input_palette()
        self.input.setPlaceholderText("与 CodePulse 协作")
        # 高度由 PromptEdit 按内容自己算（单行 43，最多 8 行后转滚动条），
        # 长高时通过 heightChanged 触发重排，把 composer 顶上去、对话区让位。
        self._compose_relayout = QTimer(self)
        self._compose_relayout.setSingleShot(True)
        self._compose_relayout.setInterval(0)
        self._compose_relayout.timeout.connect(self._layout_stage)
        self.input.heightChanged.connect(self._schedule_compose_relayout)
        self.input.setTabChangesFocus(True)
        self.input.submitted.connect(self.send)
        self.input.filesAttached.connect(self._add_files)
        self.input.imageAttached.connect(self._paste_image)
        self.input.setToolTip("Enter 发送 · Shift+Enter 换行")
        self.input.textChanged.connect(self._input_changed)
        self.input.completion_provider = self._command_completions
        self.prompt_history = prompt_history.load(self.project / ".codepulse")
        compose.addWidget(self.input)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(5)
        self.toolbar = toolbar
        self.add_button = button("+", self._show_add_menu, "addAttachment", 30)
        self._add_menu = None
        self.add_button.setFixedHeight(34)
        self.add_button.setToolTip("添加附件")
        toolbar.addWidget(self.add_button)
        self.permission_menu = GlassSelector("工具权限")
        self.permission_menu.setProperty("composerFlat", True)
        self.permission_menu.setProperty("hideArrow", True)
        self.permission_menu.setFont(text_font(14))
        for title, mode, description, icon in PERMISSION_CHOICES:
            self.permission_menu.addItem(title, mode, description, icon, PERMISSION_SHORT_TITLES[mode])
        self.permission_menu.currentIndexChanged.connect(self._permission_changed)
        toolbar.addWidget(self.permission_menu)
        self.plan_badge = label("计划模式", "badge")
        toolbar.addWidget(self.plan_badge)
        self.plan_badge.hide()
        toolbar.addStretch()
        self.context_ring = desktop_panels.ContextRing(self)
        self.context_ring.setProperty("composerCompact", True)
        toolbar.addWidget(self.context_ring, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.provider_menu = GlassSelector("选择模型")
        self.provider_menu.setProperty("composerFlat", True)
        self.provider_menu.setFont(text_font(14))
        for provider in self.providers:
            self.provider_menu.addItem(provider.model, provider.name, provider.name)
        self.provider_menu.currentIndexChanged.connect(self._provider_changed)
        toolbar.addWidget(self.provider_menu)
        # 圆心要跟模型名「中心对中心」，而不是跟行盒居中。
        self.context_ring.align_with(self.provider_menu)
        self.capability_menu = GlassSelector("能力模式")
        self.capability_menu.setProperty("composerFlat", True)
        self.capability_menu.setProperty("modelSelector", True)
        self.capability_menu.setFont(text_font(14))
        for title, mode, description, _prompt in CAPABILITY_MODES:
            self.capability_menu.addItem(title, mode, description)
        self.capability_menu.currentIndexChanged.connect(self._capability_changed)
        toolbar.addWidget(self.capability_menu)
        self.stop_button = button("停止", self.stop, "stop", 34)
        self.stop_button.setFixedHeight(34)
        self.stop_button.setAccessibleName("停止回复")
        self.stop_button.setToolTip("停止回复")
        self.stop_button.hide()
        self.send_button = button("↑", self.send, "send", 34)
        self.send_button.setFixedHeight(34)
        self.send_button.setToolTip("发送消息 · Enter")
        self.send_button.setEnabled(False)
        self.send_controls = QStackedWidget()
        self.send_controls.setFrameShape(QFrame.Shape.NoFrame)
        self.send_controls.setFixedSize(34, 34)
        self.send_controls.addWidget(self.send_button)
        self.send_controls.addWidget(self.stop_button)
        toolbar.addWidget(self.send_controls)
        compose.addLayout(toolbar)
        self.status = label("", "muted")
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        theme.style_widget(self.status, "font-size: 12px; color: #626970;")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        # A compact, stable notification lane leaves about half the previous
        # bottom gap (18px instead of 24px plus the outer 8px margin).
        # Notifications can change without shifting the composer or its controls.
        self.status_slot = QWidget()
        self.status_slot.setFixedHeight(18)
        status_layout = QVBoxLayout(self.status_slot)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.addWidget(self.status)
        self.compose_layout.addWidget(self.status_slot)
        self.status.hide()
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self._set_status(""))

        # composer 恒白，子控件的浅色模板 / lightIsland 属性要在 _build 收尾钉一遍。
        self._style_composer_surface()
        self.file_workspace = FileWorkspace(self)
        self.workspace_splitter.addWidget(self.file_workspace)
        self.workspace_splitter.setStretchFactor(0, 1)
        self.workspace_splitter.setStretchFactor(1, 0)
        self.workspace_splitter.splitterMoved.connect(lambda *_: self._schedule_compose_relayout())
        self.file_workspace.sync_visibility()

    def showEvent(self, event):
        super().showEvent(event)
        self.acrylic_enabled = apply_acrylic(self)
        self._sync_window_shape()
        self._refresh_topbar_icons()
        self._layout_stage()
        # 从最小化/隐藏恢复：背景动画重新跑起来。
        self._keep_animating()

    def event(self, event):
        handled = super().event(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange:
            self._sync_window_shape()
            self.update()
        return handled

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is getattr(self, "stage", None) and kind == QEvent.Type.Resize:
            relayout = getattr(self, "_compose_relayout", None)
            if relayout is not None:
                relayout.start()
        if watched is self and kind == QEvent.Type.WindowActivate:
            self._sync_appearance()
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton \
                and belongs_to(self, watched):
            self._clear_editor_selection(watched)
        if kind in _ACTIVITY_EVENTS and belongs_to(self, watched):
            self._keep_animating()
        return super().eventFilter(watched, event)

    def _clear_editor_selection(self, watched) -> None:
        """点击编辑器外面时清掉选区，并让编辑器交还焦点。

        候选集只取「当前有选区的编辑器」加上正在输入的那个。原实现对全窗口做三遍
        `findChildren`，长会话下每次左键都要遍历上万个控件（实测 ~10ms），而且是
        在 UI 线程上。有选区才有东西可清，没选区的控件根本不必进循环。
        """
        targets = set(editors_with_selection())
        focused = QApplication.focusWidget()
        if isinstance(focused, (ChatTextBrowser, ChatPlainTextEdit, ChatLineEdit)):
            targets.add(focused)
        for editor in targets:
            # 点在自己身上是要选文本，别把刚拖出来的选区清掉。
            if watched is editor or editor.isAncestorOf(watched):
                continue
            editor.clear_selection()
            if editor.hasFocus():
                editor.clearFocus()

    def resizeEvent(self, event):
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.hide_popup()
        super().resizeEvent(event)
        self._sync_window_shape()
        if hasattr(self, "stage"):
            QTimer.singleShot(0, self._layout_stage)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._sync_window_shape()
            self.update()

    def _window_path(self):
        path = QPainterPath()
        radius = 0 if self.isMaximized() else WINDOW_RADIUS
        # Extend painted coverage beyond the native mask so DPI rounding
        # cannot leave an unpainted sliver inside the outer corner.
        path.addRoundedRect(QRectF(self.rect()).adjusted(-.5, -.5, .5, .5), radius, radius)
        return path

    def _sync_window_shape(self, radius=WINDOW_RADIUS):
        clip_native_glass(self, radius)

    def _schedule_compose_relayout(self):
        """输入框长高/缩矮后重排 composer，让 dialog 区跟着让位。

        不能同步直接排：`setFixedHeight()` 只是把 LayoutRequest **投递**给父布局，
        这一刻读 `compose_layout.sizeHint()` 拿到的还是旧值（实测仍是 139，
        真正的 244 要等事件派发之后）。所以延后一拍，与 `resizeEvent` 的做法一致；
        `start()` 会重启单次定时器，连续输入时自然合并成一次重排。
        """
        if not hasattr(self, "stage"):
            return
        navigation = getattr(self, "sidebar_navigation", None)
        if navigation is not None:
            self.composer.layout().invalidate()
            self.composer.updateGeometry()
            navigation.surface.layout().invalidate()
            navigation.surface.updateGeometry()
            self.compose_layout.invalidate()
        self._compose_relayout.start()

    def _refresh_topbar_icons(self):
        """重贴顶栏图标：颜色随主题、清晰度随显示器 dpr。

        两件事都必须"重贴"而不是一次算好——``refresh_widgets()`` 只管样式表，
        管不到 QIcon；而构造期窗口还没拿到真实 ``devicePixelRatio``，
        那时渲染的位图在高 DPI 屏上会被放大插值、发糊。
        ``permission_icon`` 按 (图标, 颜色, 尺寸, dpr) 缓存，重贴不会重复渲染。
        """
        if getattr(self, "topbar", None) is None:
            return
        workspace = getattr(self, "file_workspace", None)
        if workspace is not None:
            workspace.sync_theme()
            workspace.refresh_toggle_icon()
        ink = theme.color(typography.INK).name()
        spark_blue = theme.color("#2f7ae5").name()
        ratio = self.devicePixelRatioF()
        for widget, kind, size, color in (
            (self.share_button, "share", 14, ink),
            (self.spark_badge, "spark", 15, spark_blue),
            (self.more_button, "more", 17, ink),
        ):
            widget.setIcon(QIcon(permission_icon(f"top-{kind}", color, size, ratio)))
            widget.setIconSize(QSize(size, size))

    def _topbar_menu(self, anchor, actions):
        """在顶栏按钮正下方弹出动作菜单（复用会话菜单那套玻璃弹窗）。

        右对齐到按钮右缘，再夹进屏幕可用区域——顶栏按钮天生贴着窗口右边，
        不夹的话菜单会有一半在屏幕外。
        """
        menu = GlassSessionPopup(self, actions)
        self._topbar_popup = menu
        corner = anchor.mapToGlobal(QPoint(anchor.width(), anchor.height()))
        screen = QApplication.screenAt(corner) or QApplication.primaryScreen()
        bounds = screen.availableGeometry()
        menu.move(min(corner.x() - menu.width(), bounds.right() - menu.width()),
                  min(corner.y() + 5, bounds.bottom() - menu.height()))
        menu.show()

    # ── 顶栏右侧动作 ────────────────────────────────────────────────
    # 注意：☰（侧栏开关）与「项目名 › 会话标题 › ●」面包屑属于顶栏**左侧**，
    # 不在这一组里，行为与样式都保持原样。

    def _share_menu(self):
        """∽ 分享会话：导出 / 复制全文 / 在文件管理器中显示。"""
        if self.busy:
            return
        self._topbar_menu(self.share_button, [
            ("导出 Markdown", lambda: self._export_current_session("markdown")),
            ("导出 JSON", lambda: self._export_current_session("json")),
            (None, None),
            ("复制全文", self._copy_conversation),
            ("在文件夹中显示", self._reveal_project_folder),
        ])

    def _current_session_title(self):
        return self.chat_title.toolTip() or self.chat_title.text()

    def _export_current_session(self, fmt):
        if not self.session_id or not self.conversation.history:
            self._set_status("当前还没有可导出的会话")
            return
        suffix = "json" if fmt == "json" else "md"
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", self._current_session_title()).strip(" .")[:48] or "会话"
        suggested = str(Path.home() / "Desktop" / f"{stem}.{suffix}")
        filters = "JSON (*.json);;Markdown (*.md)" if fmt == "json" else "Markdown (*.md);;JSON (*.json)"
        destination, _selected = QFileDialog.getSaveFileName(self, "分享会话", suggested, filters)
        if not destination:
            return
        path = Path(destination)
        if path.suffix.lower() not in {".md", ".json"}:
            path = Path(str(path) + f".{suffix}")
        try:
            export_session(str(self.project), self.session_id, path,
                           format="json" if path.suffix.lower() == ".json" else "markdown")
        except (OSError, ValueError) as exc:
            self._set_status(f"导出失败：{exc}")
            return
        self._set_status(f"已导出到 {path}", timeout_ms=4000)

    def _copy_conversation(self):
        """复制全文：按「谁说了什么」拼成纯文本，够贴到别处看。"""
        blocks = []
        for message in self.conversation.history:
            if not message.content.strip():
                continue
            blocks.append(f"{'你' if message.role == 'user' else 'CodePulse'}：\n{message.content}")
        if not blocks:
            self._set_status("当前会话还没有内容")
            return
        QApplication.clipboard().setText("\n\n".join(blocks))
        self._set_status("已复制会话全文", timeout_ms=3000)

    def _reveal_folder(self, path) -> None:
        """在系统文件管理器中打开一个目录。

        composer 上方的「此计算机」按钮走这里（`desktop_navigation.py`）：选中项目时
        定位项目目录，没选项目时定位用户目录。它原来绑的是 `w.reveal`，而全项目
        从来没有这个方法——点了直接 `AttributeError`，界面上看不出任何反应。
        """
        target = Path(path)
        if not target.is_dir():
            self._set_status(f"目录不存在：{target}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        self._set_status(f"已在文件管理器中打开 {target}", timeout_ms=3000)

    def _reveal_project_folder(self):
        self._reveal_folder(self.project)

    def _capability_menu_from_topbar(self):
        """⚡ Spark：能力模式快捷入口（与输入栏那个下拉是同一份状态）。"""
        if self.busy:
            return
        actions = []
        for title, mode, _description, _prompt in CAPABILITY_MODES:
            text = f"{title}（当前）" if mode == self.capability_mode else title
            actions.append((text, lambda checked=False, m=mode: self._pick_capability(m)))
        self._topbar_menu(self.spark_badge, actions)

    def _pick_capability(self, mode):
        if self.busy or mode not in CAPABILITY_PROMPTS:
            return
        for index in range(self.capability_menu.count()):
            if self.capability_menu.itemData(index) == mode:
                # setCurrentIndex 会发 currentIndexChanged → _capability_changed，
                # 由它统一写 capability_mode 并落盘；这里不重复做一遍。
                self.capability_menu.setCurrentIndex(index)
                self._set_status(f"能力模式：{CAPABILITY_TITLES.get(mode, mode)}", timeout_ms=2600)
                return

    def _more_menu(self):
        """⋯ 更多：针对**当前会话**的重命名 / 导出 / 删除，加设置入口。"""
        if self.busy:
            return
        self._topbar_menu(self.more_button, [
            ("重命名会话", self._rename_current_session),
            ("导出会话", lambda: self._export_current_session("markdown")),
            (None, None),
            ("删除会话", self._delete_current_session),
            ("设置", self.open_settings),
        ])

    def _rename_current_session(self):
        if not self.session_id:
            self._set_status("当前还没有会话")
            return
        proposed = self._ask_session_title(self._current_session_title())
        if proposed is None:
            return
        try:
            title = rename_session(self.project, self.session_id, proposed)
        except (OSError, ValueError) as exc:
            self._set_status(f"重命名失败：{exc}")
            return
        self._set_chat_title(title)
        self._refresh_sessions()
        self._set_status("会话已重命名", timeout_ms=3000)

    def _delete_current_session(self):
        if not self.session_id:
            self._set_status("当前还没有会话")
            return
        # 侧栏菜单里删的是"选中的那条"，这里是**正在看的这条**，破坏性更大，
        # 所以与「回滚检查点」一样先要一次明确确认。
        if not self._confirm("删除会话", f"删除会话「{self._current_session_title()}」？此操作不可撤销。", "删除"):
            return
        try:
            if not delete_session(self.project, self.session_id):
                raise FileNotFoundError("会话不存在")
        except (OSError, ValueError) as exc:
            self._set_status(f"删除失败：{exc}")
            return
        self.new_chat()
        self._refresh_sessions()
        self._set_status("会话已删除", timeout_ms=3000)

    def _layout_stage(self):
        # 顶栏由外层布局管理（全宽、固定高），这里不再手工定位它。
        navigation = getattr(self, "sidebar_navigation", None)
        if navigation is not None:
            navigation.sync_context_visibility()
        # 输入框随聊天区域缩放，通常占约三分之二，两侧保留相等留白。
        # 宽屏封顶 920px；窄屏先保证工具栏空间，再按实际可用宽度收窄。
        scrollbar_width = self.transcript.verticalScrollBar().sizeHint().width()
        scroll_space = scrollbar_width+self.transcript.SCROLL_GAP
        # 两侧留出相同空隙，右侧空隙还需容纳对话滚动条。
        max_width = max(1, self.stage.width()-2*(8+scroll_space))
        width = min(COMPOSER_WIDTH, max_width,
                    max(COMPOSER_MIN_WIDTH, round(self.stage.width()*COMPOSER_STAGE_RATIO)))
        self.plan_badge.setVisible(self.plan_mode)
        visible_controls = [self.toolbar.itemAt(index).widget() for index in range(self.toolbar.count())]
        visible_controls = [widget for widget in visible_controls if widget is not None and not widget.isHidden()]
        reserved = 30 + len(visible_controls)*self.toolbar.spacing()
        for widget in visible_controls:
            if widget is not self.provider_menu:
                reserved += min(widget.maximumWidth(), max(widget.minimumWidth(), widget.sizeHint().width()))
        self.provider_menu.setMaximumWidth(max(85, min(240, width-reserved)))
        height = self.compose_layout.sizeHint().height()
        # 输入卡片**严格水平居中**：左右两侧空白宽度必须相等。
        # 曾经的写法是按主区域宽度的固定比例取 x（`round(width*.16)`），那是照着
        # 745px 宽的参考窗口调的——宽度一变，左右间隙就不再相等（1440 偏左 14px、
        # 1100 偏右 28px），用户直接截图报过。这里改成用剩余空间除以二，
        # 与窗口宽度、窄屏回退、内容动态变化都无关。
        # 右侧那一栏对滚动条的预留（`scroll_space`）已经通过 `max_width` 收进
        # 卡片宽度里，所以横向只需对"stage 宽度减去卡片宽度"二分即可，
        # 不能再额外扣，否则又会偏左。
        x = max(0, round((self.stage.width()-width)/2))
        bottom_margin = 0 if self.showing_chat else 20
        desired_y = self.stage.height()-height-bottom_margin if self.showing_chat else round(self.stage.height()*.68-height/2)
        y = min(max(0, desired_y), max(0, self.stage.height()-height-bottom_margin))
        self.compose_group.setGeometry(x, y, width, height)
        self.compose_layout.activate()
        # Align with the composer card itself, independent of the narrower
        # project context strip. Keep the actual scrollbar outside that lane.
        composer_left = self.composer.mapTo(self.stage, QPoint(0, 0)).x()
        composer_width = self.composer.width()
        # Reserve the existing scrollbar/gap before resizing. Temporarily using
        # just the scrollbar width reflowed every message twice on every switch.
        reserved_width = max(scrollbar_width+self.transcript.SCROLL_GAP,
                             self.transcript.width()-self.transcript.viewport().width())
        transcript_width = min(self.stage.width()-composer_left, composer_width+reserved_width)
        self.transcript.setGeometry(composer_left, 0, transcript_width, max(1, y-12))
        reference = getattr(self, "reference_chrome", None)
        if reference:
            reference.sync()
        if navigation:
            navigation.fit_projects()

    def _set_chat_mode(self, active):
        self.showing_chat = active
        workspace = getattr(self, "file_workspace", None)
        if workspace is not None:
            workspace.sync_context()
        self.welcome.setVisible(not active)
        self.transcript.setVisible(active)
        self.compose_layout.invalidate()
        self._layout_stage()

    def _refresh_light(self):
        if self.busy:
            # 跑任务时这盏灯还有实际作用：它驱动用时计时与阶段文案。
            self._light_deadline = time.monotonic() + IDLE_ANIMATION_SECONDS
        elif time.monotonic() >= self._light_deadline:
            # 空闲：界面是静止的，没有东西需要重绘，把定时器停掉省 CPU。
            self._light_timer.stop()
            return
        if not self.isVisible() or self.isMinimized():
            return
        self.update()
        if self.busy and not self._last_error:
            activity = self.transcript.activity()
            if activity is not None:
                activity.set_phase(self._turn_stage)
                activity.tick()

    def _keep_animating(self):
        """有用户操作就把背景动画续期（必要时重新启动定时器）。"""
        self._light_deadline = time.monotonic() + IDLE_ANIMATION_SECONDS
        if not self._light_timer.isActive():
            self._light_timer.start(LIGHT_INTERVAL_MS)

    # ---- 工作状态（驱动顶栏底部状态线的橙黄脉动）----------------------

    @property
    def busy(self) -> bool:
        """模型是否正在工作。"""
        return self._busy

    @busy.setter
    def busy(self, value: bool) -> None:
        """用 property 而不是逐个改赋值点。

        ``self.busy`` 在发送/压缩/工具执行等多条流程里被赋值，散落在各处；
        集中在这里同步状态线，将来新增赋值点也不会漏掉动效。
        """
        value = bool(value)
        self._busy = value
        topbar = getattr(self, "topbar", None)
        if topbar is not None:
            topbar.set_busy(value)

    def _set_status(self, text, *, timeout_ms=0):
        # A newer message replaces the previous notification and its timeout.
        self._status_timer.stop()
        if not text:
            text = self._usage_text()
        self.status.setText(text)
        self.status.setToolTip(text)
        # Keep the internal status for command routing, but don't show footer
        # notifications. The fixed slot preserves the requested bottom spacing.
        self.status.hide()
        if text and timeout_ms > 0:
            self._status_timer.start(timeout_ms)

    def _set_chat_title(self, title):
        full = re.sub(r"^[•·]\s*", "", " ".join((title or "").split())).strip() or "新会话"
        self.chat_title.setText(full if len(full) <= 20 else full[:20].rstrip("，,。.;； ")+"…")
        self.chat_title.setToolTip(full)

    def paintEvent(self, event):
        elapsed = time.monotonic()-self._started
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setClipPath(self._window_path())
            area = QRectF(self.rect())
            if not self._background_pixmap.isNull():
                painter.fillRect(area, theme.color(230, 237, 245))
                self._paint_background_image(painter)
                return
            painter.setPen(Qt.PenStyle.NoPen)
            # 无背景图时的窗口底：开亚克力走一层银灰纱幕，否则走实体浅灰。
            # 取色放在绘制时而不是模块导入期，否则主题切换后这里会留在浅色档。
            painter.setBrush(
                theme.color(241, 245, 249, 68)
                if self.acrylic_enabled
                else theme.color(241, 244, 247, 195)
            )
            painter.drawRoundedRect(area, 0 if self.isMaximized() else WINDOW_RADIUS, 0 if self.isMaximized() else WINDOW_RADIUS)
            if not self.isMaximized():
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(theme.color(255, 255, 255, 95), .65))
                painter.drawRoundedRect(area, WINDOW_RADIUS, WINDOW_RADIUS)
            center = QPointF(self.width()*(.55+.15*math.sin(elapsed*.04)), self.height()*.4)
            sheen = QRadialGradient(center, self.width()*.7)
            sheen.setColorAt(0, theme.color(255, 255, 255, 26))
            sheen.setColorAt(1, theme.color(255, 255, 255, 0))
            painter.fillRect(area, sheen)
            painter.setPen(Qt.PenStyle.NoPen)
            for i, (u, v, radius, phase) in enumerate(self._stars):
                painter.setBrush(theme.color(255, 255, 255, round(55+55*(.5+.5*math.sin(elapsed*.4+phase)))))
                painter.drawEllipse(QPointF(u*self.width(), v*self.height()), radius, radius)
                if i % 29 == 0:
                    painter.setPen(QPen(theme.color(255, 255, 255, 120), .65))
                    x, y = u*self.width(), v*self.height()
                    painter.drawLine(QPointF(x-2, y), QPointF(x+2, y))
                    painter.drawLine(QPointF(x, y-2), QPointF(x, y+2))
                    painter.setPen(Qt.PenStyle.NoPen)

    @staticmethod
    def _make_settings() -> QSettings:
        """Use one explicit file across desktop and development launch contexts."""
        from .desktop_settings import open_desktop_settings
        return open_desktop_settings(settings_factory=QSettings)

    def _profile_stale(self) -> bool:
        """别的进程在本次启动之后改过这份档案 —— 别再写回我的旧快照。"""
        from .desktop_settings import overwritten_by_another_process
        return overwritten_by_another_process(self._settings, getattr(self, "_profile_stamp", None))

    @staticmethod
    def _read_background(path, *, quiet=False):
        if not path:
            return QPixmap()
        source = Path(path)
        try:
            if source.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
                raise ValueError("请选择 PNG、JPEG、WebP 或 BMP 图片")
            if not source.is_file() or source.stat().st_size > 30*1024*1024:
                raise ValueError("图片不存在或超过 30 MB")
            reader = QImageReader(str(source))
            reader.setAutoTransform(True)
            size = reader.size()
            if size.isValid() and max(size.width(), size.height()) > 4096:
                scale = 4096/max(size.width(), size.height())
                reader.setScaledSize(QSize(max(1, round(size.width()*scale)),
                                           max(1, round(size.height()*scale))))
            image = reader.read()
            if image.isNull():
                raise ValueError("无法读取这张图片")
            return QPixmap.fromImage(image)
        except (OSError, ValueError):
            if quiet:
                return QPixmap()
            raise

    _compose_background = staticmethod(compose_background)

    def _paint_background_image(self, painter, *, soft=False):
        ratio = self.devicePixelRatioF()
        # 档位必须进 key：`compose_background` 的衬底（fit 模式的留白、无图时的整片底色）
        # 是跟着主题取的，不重算的话切深色后那圈浅色留白会一直留在缓存里。
        key = (self.width(), self.height(), ratio, self._background_pixmap.cacheKey(),
               self.background_fit, self.background_position, self.background_zoom,
               self.background_focus_x, self.background_focus_y, theme.current())
        if key != self._background_cache_key:
            pixels = QSize(max(1, round(self.width()*ratio)), max(1, round(self.height()*ratio)))
            self._background_scaled = self._compose_background(
                self._background_pixmap, pixels, self.background_fit, self.background_position,
                self.background_zoom, self.background_focus_x, self.background_focus_y)
            small = self._background_scaled.scaled(
                max(1, self._background_scaled.width()//2), max(1, self._background_scaled.height()//2),
                Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
            self._glass_background_scaled = small.scaled(
                self._background_scaled.size(), Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation)
            self._background_scaled.setDevicePixelRatio(ratio)
            self._glass_background_scaled.setDevicePixelRatio(ratio)
            self._background_cache_key = key
        painter.drawPixmap(QPointF(0, 0), self._glass_background_scaled if soft else self._background_scaled)

    def _commit_background(self, values):
        """Persist touched keys before applying them; a failed flush leaves the UI intact."""
        from .desktop_background_state import BACKGROUND_IMAGE_COMMIT_KEY, apply_saved_background
        from .desktop_appearance_audit import record_appearance_event

        values = dict(values)
        if "background_image" in values:
            values[BACKGROUND_IMAGE_COMMIT_KEY] = values["background_image"] or ""

        settings = desktop_panels._settings_for_write(self._settings)
        settings.sync()
        previous = {key: (settings.contains(key), settings.value(key, None)) for key in values}
        try:
            for key, value in values.items():
                if value is None:
                    settings.remove(key)
                else:
                    settings.setValue(key, value)
            desktop_panels._sync_settings(settings)
        except OSError as exc:
            for key, (present, value) in previous.items():
                if present:
                    settings.setValue(key, value)
                else:
                    settings.remove(key)
            # QSettings retains its first error; flush the restored keys without
            # treating that sticky status as a second transaction failure.
            settings.sync()
            if settings is not self._settings:
                self._settings.sync()
            self._set_status(f"保存背景设置失败：{exc}")
            record_appearance_event(settings, "wallpaper-save-failed", requested=values,
                                    error=str(exc))
            return False
        record_appearance_event(settings, "wallpaper-saved",
                                before={key: raw for key, (_, raw) in previous.items()},
                                after=values)
        # Tests may swap this window's settings backend after construction.
        # Apply its actual store before broadcasting through the coordinator.
        if settings is not self._settings:
            self._settings.sync()
        apply_saved_background(self)
        controller = getattr(self, "_appearance_controller", None)
        if controller is not None:
            controller.refresh()
        return True

    def _apply_background_layout(self, mode, position, zoom=1., focus_x=.5, focus_y=.5):
        return self._commit_background({
            "background_fit": mode if mode in {"fit", "fill", "custom"} else "fit",
            "background_position": position if position in {"top", "center", "bottom"} else "center",
            "background_zoom": bounded_number(zoom, 1., 1., 4.),
            "background_focus_x": bounded_number(focus_x, .5, 0., 1.),
            "background_focus_y": bounded_number(focus_y, .5, 0., 1.),
        })

    @staticmethod
    def _background_storage_dir():
        return Path.home() / ".codepulse" / "desktop-backgrounds"

    def _apply_background_selection(self, selection):
        if not selection:
            return self._commit_background({"background_image": None, "background_name": None})
        temporary = None
        try:
            import tempfile

            self._read_background(selection)
            source = Path(selection)
            content = source.read_bytes()
            if len(content) > 30*1024*1024:
                raise ValueError("图片超过 30 MB")
            directory = self._background_storage_dir()
            directory.mkdir(parents=True, exist_ok=True)
            # Never replace current.png: an unsuccessful settings commit must
            # leave every previously committed wallpaper file available.
            target = directory / ("wallpaper-" + hashlib.sha256(content).hexdigest() + source.suffix.lower())
            if not target.is_file() or target.read_bytes() != content:
                with tempfile.NamedTemporaryFile(dir=directory, prefix="wallpaper-", suffix=".tmp", delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(content)
                temporary.replace(target)
                temporary = None
            self._read_background(str(target))
            name = source.name
            if str(source) == self.background_image_path and self.background_image_name:
                name = self.background_image_name
            return self._commit_background({"background_image": str(target), "background_name": name})
        except (OSError, ValueError) as exc:
            self._set_status(f"设置背景图片失败：{exc}")
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    logging.getLogger(__name__).warning("无法清理未提交的背景临时文件", exc_info=True)

    def nativeEvent(self, event_type, message):
        if sys.platform == "win32" and not self.isMaximized():
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x84:
                from PySide6.QtGui import QCursor
                point = self.mapFromGlobal(QCursor.pos())
                left, right = point.x() < 6, point.x() > self.width()-6
                top, bottom = point.y() < 6, point.y() > self.height()-6
                near_left, near_right = point.x() < WINDOW_RADIUS+4, point.x() > self.width()-WINDOW_RADIUS-4
                near_top, near_bottom = point.y() < WINDOW_RADIUS+4, point.y() > self.height()-WINDOW_RADIUS-4
                result = (13 if (left and near_top) or (top and near_left) else
                          14 if (right and near_top) or (top and near_right) else
                          16 if (left and near_bottom) or (bottom and near_left) else
                          17 if (right and near_bottom) or (bottom and near_right) else
                          10 if left else 11 if right else 12 if top else 15 if bottom else None)
                if result is not None:
                    return True, result
        return super().nativeEvent(event_type, message)

    def toggle_maximized(self):
        self.showNormal() if self.isMaximized() else self.showMaximized()
        self.max_button.setText("❐" if self.isMaximized() else "□")

    def _input_changed(self):
        self.send_button.setEnabled(
            bool(self.input.toPlainText().strip() or self._attached_files or self._attached_images)
            and not self.busy
            and not self._input_locked
        )
        self._show_command_hint()

    def _show_command_hint(self):
        """Offer slash-command candidates above the composer, without a popup."""
        if self.busy:
            return
        candidates = self._command_completions(self.input.toPlainText())
        if candidates:
            names = "  ".join(f"/{command.name}" for command in candidates[:6])
            suffix = "  …" if len(candidates) > 6 else "  ·  Tab 补全"
            self._set_status(f"命令：{names}{suffix}")
        elif self.status.text().startswith("命令："):
            self._set_status("")

    def _refresh_attachments(self):
        for chip in self.file_chip_buttons:
            self.attachment_layout.removeWidget(chip)
            chip.deleteLater()
        self.file_chip_buttons.clear()
        for path in self._attached_files:
            file_path = Path(path)
            chip = LiquidPanel(radius=12, strength=.45)
            chip.setProperty("lightIsland", True)   # 画在 composer 白卡上
            chip.setFixedHeight(29)
            row = QHBoxLayout(chip)
            row.setContentsMargins(9, 0, 3, 0)
            row.setSpacing(3)
            name = chip.fontMetrics().elidedText(file_path.name, Qt.TextElideMode.ElideMiddle, 130)
            name_label = label("▤  " + name)
            name_label.setToolTip(str(file_path))
            row.addWidget(name_label)
            remove = button("×", lambda _checked=False, key=path: self._remove_file(key), "attachmentRemove", 23)
            remove.setToolTip("移除 " + file_path.name)
            row.addWidget(remove)
            self.attachment_layout.insertWidget(self.attachment_layout.count()-1, chip)
            self.file_chip_buttons.append(chip)
        for key, image in self._attached_images.items():
            chip = LiquidPanel(radius=10, strength=.45)
            chip.setProperty("lightIsland", True)   # 画在 composer 白卡上
            chip.setFixedHeight(42)
            row = QHBoxLayout(chip)
            row.setContentsMargins(4, 3, 3, 3)
            thumbnail = QPushButton()
            thumbnail.setFixedSize(44, 34)
            thumbnail.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(thumbnail, "border:none; border-radius:6px; background:rgba(255,255,255,50);")
            thumbnail.clicked.connect(lambda _checked=False, image=image: preview_image(image, self))
            thumbnail.setIcon(QIcon(image_pixmap(image)))
            thumbnail.setIconSize(QSize(40, 30))
            thumbnail.setToolTip(image.name + " · 点击预览")
            row.addWidget(thumbnail)
            remove = button("×", lambda _checked=False, key=key: self._remove_file(key), "attachmentRemove", 23)
            remove.setToolTip("移除 " + image.name)
            row.addWidget(remove)
            self.attachment_layout.insertWidget(self.attachment_layout.count()-1, chip)
            self.file_chip_buttons.append(chip)
        self.attachment_strip.setVisible(bool(self._attached_files or self._attached_images))
        self._style_attachment_surface()   # 芯片是重建的，浅色模板要重设
        self.compose_layout.invalidate()
        self._layout_stage()
        self._input_changed()

    def _remove_file(self, path):
        if not self.busy:
            self._attached_files.pop(path, None)
            self._attached_images.pop(path, None)
            self._refresh_attachments()

    def _show_add_menu(self):
        if self.busy:
            return
        if self._add_menu is not None:
            self._add_menu.close()
            return
        menu = GlassAddPopup(self.add_button, [
            # 点「文件」直接弹文件选择框：中间那层「添加文件/打开文件夹」子菜单
            # 是多一跳（用户实测反馈）。换工作文件夹走侧栏「项目」区的「＋」。
            ("file", "文件", "file", "添加图片或文本文件，也可粘贴截图", self._choose_files),
            ("goal", "目标", "goal", "设置或查看长期任务目标", self._edit_goal),
            ("plan", "计划", "plan", "进入或退出计划模式", self._toggle_plan_mode),
            ("feedback", "反馈", "feedback", "发送关于当前会话的反馈", self._send_feedback),
        ], self.composer.width())
        self._add_menu = menu
        menu.move(self.composer.mapToGlobal(QPoint(0, -menu.height()-8)))
        menu.show()

    @staticmethod
    def _goal_key(project):
        identity = hashlib.sha256(str(project).casefold().encode("utf-8")).hexdigest()
        return f"goals/{identity}"

    def _ask_text(self, title, initial, placeholder, accept_text):
        dialog = GlassDialog(self)
        dialog.setWindowTitle(title)
        dialog.setModal(True)
        dialog.setFixedWidth(560)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(15)
        layout.addWidget(label(title, font_size=20))
        editor = ChatPlainTextEdit(initial)
        editor.setFont(text_font(15))
        editor.setPlaceholderText(placeholder)
        editor.setFixedHeight(145)
        theme.style_widget(editor, "QPlainTextEdit { background: rgba(255,255,255,65); border: 1px solid rgba(255,255,255,150); border-radius: 12px; padding: 9px; color: #202124; }")
        layout.addWidget(editor)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button("取消", dialog.reject))
        actions.addWidget(button(accept_text, dialog.accept, "newChat"))
        layout.addLayout(actions)
        QTimer.singleShot(0, editor.setFocus)
        return editor.toPlainText().strip() if dialog.exec() == QDialog.DialogCode.Accepted else None

    def _edit_goal(self):
        if self.busy:
            return
        goal = self._ask_text("长期任务目标", self.goal_text, "描述你希望 CodePulse 持续关注的目标；留空并保存可清除。", "保存")
        if goal is None:
            return
        self.goal_text = goal
        key = self._goal_key(self.project)
        if goal:
            self._settings.setValue(key, goal)
        else:
            self._settings.remove(key)
        self._settings.sync()
        self._set_status("目标已保存，将用于后续对话" if goal else "目标已清除")

    def _toggle_plan_mode(self):
        if self.busy:
            return
        self.plan_mode = not self.plan_mode
        self.plan_badge.setVisible(self.plan_mode)
        self.permission_menu.setEnabled(not self.plan_mode)
        self._set_status("计划模式：只读调查并制定方案，再次点击“计划”可退出" if self.plan_mode else "已退出计划模式")
        self._layout_stage()

    def _send_feedback(self):
        if self.busy:
            return
        if not self.conversation.history:
            self._set_status("请先开始一个会话，再发送反馈")
            return
        feedback = self._ask_text("反馈当前会话", "", "描述哪里需要调整，反馈会作为当前会话的消息发送。", "发送")
        if not feedback:
            return
        draft = self.input.toPlainText()
        self.input.setPlainText("关于当前会话的反馈：\n" + feedback)
        self.send()
        self.input.setPlainText(draft)

    def _choose_files(self):
        if self.busy:
            return
        paths, _filter = QFileDialog.getOpenFileNames(self, "添加文件", str(self.project))
        self._add_files(paths)

    def _add_files(self, paths):
        if self.busy or self._input_locked:
            return
        errors = []
        for selected in paths:
            path = Path(selected).resolve()
            key = str(path)
            if key in self._attached_files:
                continue
            try:
                if path.suffix.lower() in IMAGE_SUFFIXES:
                    if len(self._attached_images) >= MAX_IMAGES:
                        raise ValueError("最多添加 4 张图片")
                    if key not in self._attached_images:
                        self._attached_images[key] = read_image(path)
                    continue
                if len(self._attached_files) >= 4:
                    errors.append("最多添加 4 个文本文件")
                    break
                if path.stat().st_size > 96_000:
                    raise ValueError("文件超过 96 KB")
                content = path.read_text(encoding="utf-8-sig")
                if "\x00" in content:
                    raise ValueError("暂不支持二进制文件")
                if sum(len(text.encode("utf-8")) for text in self._attached_files.values()) + len(content.encode("utf-8")) > 192_000:
                    raise ValueError("附件总量超过 192 KB")
                self._attached_files[key] = content
            except UnicodeError:
                errors.append(f"{path.name}：暂不支持非 UTF-8 文本或二进制文件")
            except (OSError, ValueError) as exc:
                errors.append(f"{path.name}：{exc}")
        self._refresh_attachments()
        self._set_status("；".join(errors) if errors else "")

    def _paste_image(self, image):
        if self.busy or self._input_locked:
            return
        try:
            if len(self._attached_images) >= MAX_IMAGES:
                raise ValueError("最多添加 4 张图片")
            if isinstance(image, QPixmap):
                image = image.toImage()
            block = encode_image(image, f"截图-{len(self._attached_images)+1}.png")
            key = "clipboard:" + hashlib.sha256(block.data.encode("ascii")).hexdigest()
            self._attached_images.setdefault(key, block)
            self._refresh_attachments()
            self._set_status("截图已添加，点击缩略图可预览")
        except (ValueError, TypeError) as exc:
            self._set_status(str(exc))

    def _provider_window(self, index=None) -> int:
        providers = getattr(self, "providers", [])
        if not providers:
            return 200_000
        position = self.provider_index if index is None else index
        return desktop_panels.resolve_window_tokens(providers[min(max(position, 0), len(providers) - 1)])

    def _provider_changed(self, index):
        if not self.busy:
            self.provider_index = index
            self._sync_provider_runtime()
            self._persist_preferences(provider_index=index)

    def _sync_provider_runtime(self) -> None:
        """把依赖"当前 provider"的运行时对象重新对齐。

        模型配置变了（换模型、或在设置里改了接入列表）之后，skill 执行器、
        上下文窗口和圆环都还指着旧的那一份，必须整体刷新一次。
        """
        if not self.providers:
            return
        index = min(max(self.provider_index, 0), len(self.providers) - 1)
        executor = getattr(self, "skill_executor", None)
        if executor is not None:
            executor.config = self.providers[index]
        self.context_window = self._provider_window(index)
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.refresh()

    def _persist_provider_changes(self, builder) -> Path | None:
        """把设置窗「模型」页的草稿写回 config.yaml，并把新配置装回运行时。

        写盘失败**不中断**偏好保存：权限 / 外观该存还是要存，模型这次没存上
        只报一行状态，用户下次再点保存即可。
        """
        changed = getattr(builder, "providers_changed", None)
        if not callable(changed) or not changed():
            return None
        providers = builder.result_providers()
        if not providers:
            return None
        try:
            path = save_providers(self.project, providers, user_config=self.user_config_path)
            self.config = load(path)
        except (OSError, ConfigError) as exc:
            self._set_status(f"保存模型配置失败：{exc}")
            return None
        self.providers = self.config.providers
        self.provider_index = min(max(self.provider_index, 0), max(0, len(self.providers) - 1))
        self._rebuild_provider_menu()
        self._sync_provider_runtime()
        return path

    def _capability_changed(self, index):
        if not self.busy:
            mode = self.capability_menu.itemData(index)
            if mode in CAPABILITY_PROMPTS:
                self.capability_mode = mode
                self._persist_preferences(capability_mode=mode)
                self._apply_pulse_speed(mode)

    def _apply_pulse_speed(self, mode=None):
        """把能力模式对应的脉动周期推给顶栏状态线。

        单一落点：能力模式在若干处被设置（下拉、顶栏 Spark、恢复偏好），
        全部收敛到这里，避免有哪条路径忘了同步动效。
        """
        topbar = getattr(self, "topbar", None)
        if topbar is None:
            return
        mode = self.capability_mode if mode is None else mode
        topbar.set_pulse_speed(CAPABILITY_PULSE_MS.get(mode, CAPABILITY_PULSE_FALLBACK))

    def _persist_preferences(self, **changes):
        """Write the changed fields back to the app-level store (+ the project file).

        ``appearance=False``: 改模型 / 权限 / 能力这些快捷操作只动运行时字段，
        不能把手里那份可能过期的外观快照提成应用级主题（见 docs/theme-settings.md）。
        """
        preferences = getattr(self, "preferences", None)
        if preferences is None:
            return
        for key, value in changes.items():
            setattr(preferences, key, value)
        try:
            desktop_panels.save_window_preferences(
                self.project, preferences, settings=self._settings, appearance=False,
                changed_fields=changes.keys())
        except OSError as exc:
            self._set_status(f"保存设置失败：{exc}")

    def _load_project_context(self, config=None):
        """（重新）加载与当前工作区绑定的配置与偏好。

        provider 列表、上下文窗口、偏好文件路径与启用工具都随工作区变化，
        因此切换工作区时必须整体重跑一遍；否则界面仍会沿用上一个工作区的
        模型与设置。初始化与 ``_set_project`` 共用这一处逻辑。

        模型配置按「项目级 → 用户级全局默认」解析：项目没有自己的
        ``.codepulse/config.yaml`` 时继承 ``~/.codepulse/config.yaml``。两者都没有时
        仍按老路径报错（提示语与改造前一致）；``_set_project`` 不会走到这个分支——
        它会把内存里的当前配置直接传进来沿用，空项目也能进去。
        """
        if config is not None:
            self.config = config
        else:
            path = resolve_config_path(self.project, user_config=self.user_config_path)
            self.config = load(path if path is not None else self.project / ".codepulse" / "config.yaml")
        self.providers = self.config.providers
        self.provider_index = 0
        self.context_window = (
            desktop_panels.resolve_window_tokens(self.providers[0]) if self.providers else 200_000
        )
        self.preferences_path = desktop_panels.preferences_path(self.project)
        self.preferences = desktop_panels.load_window_preferences(
            self.project, len(self.providers), settings=self._settings,
            persist=self._appearance_controller is None)
        self.enabled_tools = set(self.preferences.enabled_tools)
        self.max_iterations = self.preferences.max_iterations
        self.show_usage = self.preferences.show_usage
        self.show_elapsed = self.preferences.show_elapsed
        self.show_thinking = self.preferences.show_thinking
        self.capability_mode = self.preferences.capability_mode
        self._apply_pulse_speed()

    def _rebuild_provider_menu(self):
        """按新的 provider 列表重建模型下拉框（切换工作区时调用）。"""
        menu = getattr(self, "provider_menu", None)
        if menu is None:
            return
        menu.blockSignals(True)
        try:
            menu.clear()
            for provider in self.providers:
                menu.addItem(provider.model, provider.name, provider.name)
        finally:
            menu.blockSignals(False)

    def _restore_preferences(self):
        """Apply runtime choices and the latest shared appearance to this window."""
        controller = self._appearance_controller
        if controller is not None:
            controller.refresh()
            self.preferences = merge_appearance(self.preferences, controller.committed)
        preferences = self.preferences
        # Restoring selectors must not trigger autosave with a partly restored
        # snapshot, especially while a theme is being previewed.
        with QSignalBlocker(self.provider_menu), QSignalBlocker(self.permission_menu), QSignalBlocker(self.capability_menu):
            if 0 <= preferences.provider_index < self.provider_menu.count():
                self.provider_menu.setCurrentIndex(preferences.provider_index)
            for row in range(self.permission_menu.count()):
                if self.permission_menu.itemData(row) == preferences.permission_mode:
                    self.permission_menu.setCurrentIndex(row)
                    break
            for row in range(self.capability_menu.count()):
                if self.capability_menu.itemData(row) == preferences.capability_mode:
                    self.capability_menu.setCurrentIndex(row)
                    break
        self.provider_index = min(max(preferences.provider_index, 0), max(0, len(self.providers) - 1))
        self.permission_mode = preferences.permission_mode
        self.capability_mode = preferences.capability_mode
        self._apply_pulse_speed()
        self.enabled_tools = set(preferences.enabled_tools)
        self.max_iterations = preferences.max_iterations
        self.show_usage = preferences.show_usage
        self.show_elapsed = preferences.show_elapsed
        self.show_thinking = preferences.show_thinking
        appearance = controller.effective if controller is not None else preferences
        self.apply_theme(appearance.theme)
        self._apply_appearance(appearance)
        self.context_window = self._provider_window()
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.refresh()

    def _apply_input_palette(self):
        """输入框占位符颜色。

        它走 QPalette 而不是样式表——QSS 管不到 PlaceholderText。composer 是
        恒白的卡，占位符在两种档位下都用 `PromptEdit.PLACEHOLDER_INK` 这份
        浅灰；重磨冲掉后的自愈在 `PromptEdit.event` 里（Polish/StyleChange）。
        """
        input_box = getattr(self, "input", None)
        if input_box is None:
            return
        palette = input_box.palette()
        palette.setColor(QPalette.ColorRole.PlaceholderText, PromptEdit.PLACEHOLDER_INK)
        input_box.setPalette(palette)

    def _apply_input_surface_style(self, font_size=None):
        """输入框自己的样式表 = 用户字号 + 恒白卡的墨色与选区色。

        这两件事必须走**同一条** setStyleSheet 路径：只写 font-size 的话，
        `setStyleSheet` 会把白卡那份整个替换——QPlainTextEdit 的 color 落回
        窗口级样式表的深色映射（#f1f2fa），白底上就是浅墨。
        模板标记为恒白表面，主题刷新时也保持浅色墨色。
        """
        input_box = getattr(self, "input", None)
        if input_box is None:
            return
        if font_size is None:
            prefs = getattr(self, "_appearance_preferences", None)
            font_size = prefs.chat_font_size if prefs is not None else typography.BODY_SIZE
        prefs = getattr(self, "_appearance_preferences", None)
        family = prefs.chat_font_family if prefs is not None else FONT_FAMILY
        with theme.light_surface():
            theme.style_widget(
                input_box,
                "QPlainTextEdit { background: transparent; border: none; color: #202124;"
                " selection-background-color: rgba(206,216,229,155); selection-color: #303941;"
                f" font-family: {typography.font_css(family)};"
                f" font-weight: {typography.font_weight(family)}; font-size: {font_size}px; }}",
                light=True)

    def _style_composer_surface(self):
        """composer 白卡上"样式表型"子控件的浅色模板。

        `style_widget` 的语义是"模板存浅色字面量、深色档由 css() 翻一遍"——
        但 composer 是恒白的卡，这里的模板必须**贴上去就是原样**。
        显式登记 `light=True`，之后任何窗口的主题刷新也保持原色。

        绘制型的子控件（LiquidButton / GlassSelector / ContextRing / LiquidPanel
        芯片）不走这里——它们的翻档在各自 paintEvent 里，看 `lightIsland` /
        `composerFlat` / `composerCompact` 属性。
        """
        if getattr(self, "composer", None) is None:
            return
        def light(widget, sheet):
            if widget is not None:
                with theme.light_surface():
                    theme.style_widget(widget, sheet, light=True)

        edit_muted = self.edit_notice.findChild(QLabel) if getattr(self, "edit_notice", None) else None
        light(edit_muted, "QLabel { color: #626970; font-size: 14px; border: none; }")
        self._apply_input_surface_style()
        light(self.plan_badge,
              "QLabel { color: #47637c; background: rgba(244, 250, 255, 211);"
              " border: 1px solid rgba(255,255,255,225); border-radius: 7px; padding: 3px 7px;"
              " font-family: 'Segoe UI'; font-size: 12px; }")
        for item in (self.add_button, self.send_button, self.stop_button,
                     self.cancel_edit_button):
            item.setProperty("lightIsland", True)
        self._style_attachment_surface()
        # 上面的 setStyleSheet 会让 Qt 把 QSS 的 color 顺带写进 PlaceholderText，
        # 所以占位符要在所有样式表落定之后重写一遍。
        self._apply_input_palette()

    def _style_attachment_surface(self):
        """附件芯片（文件 / 图片）里的标签与按钮，同在白卡上。

        芯片本体是 LiquidPanel，翻档靠 `lightIsland` 属性（paintEvent 里处理）；
        这里补的是芯片**内部**：文件名标签（QSS 上色）与移除按钮（LiquidButton）、
        图片芯片的缩略图（QPushButton）。每次 `_refresh_attachments` 重建芯片后
        都要重跑一遍。
        """
        if not hasattr(self, "file_chip_buttons"):
            return
        widgets = []
        for chip in self.file_chip_buttons:
            widgets.append(chip)
            widgets.extend(chip.findChildren(QWidget))
        for item in widgets:
            if isinstance(item, LiquidButton):
                item.setProperty("lightIsland", True)
            elif isinstance(item, QLabel):
                with theme.light_surface():
                    theme.style_widget(item, "QLabel { color: #202124; border: none; }", light=True)
            elif isinstance(item, QPushButton):
                # 图片芯片的缩略图按钮。
                with theme.light_surface():
                    theme.style_widget(item, "border:none; border-radius:6px; background:rgba(255,255,255,50);", light=True)

    def apply_theme(self, name):
        """切换浅色 / 深色：改调色板 → 重算样式表 → 重塞亚克力着色 → 整窗重绘。

        取色不是全局状态就万事大吉：绘制代码每次 paint 都会重新问
        ``theme.color()``，但样式表字符串是"一次性算好塞给 Qt"的，所以必须
        靠 ``style_widget()`` 存下的模板重算一遍，否则滚动条、列表、按钮
        会留在旧档位。返回真正生效的档位（"跟随系统"会被解析成 light / dark）。

        **本窗口档位没变就整体跳过**：主题改变时需要重设本窗口控件树的样式表。
        长会话下实测 **120 条消息 / 1701 个控件 ≈ 280ms**。而设置窗
        每次「保存」都会经 `_restore_preferences` 走到这里——白跑一趟就是一次明显卡顿。
        新控件在构造时就已经按当前档位取过色，跳过不会留下没上色的控件。
        """
        application = QApplication.instance()
        chosen = theme.resolve(name, app=application)
        if chosen == theme.current() and self._rendered_theme == chosen:
            reference = getattr(self, "reference_chrome", None)
            if reference and reference.active != theme.is_dark():
                reference.apply()
            return chosen
        theme.set_theme(chosen, app=application)
        theme.refresh_widgets(self)
        self._style_composer_surface()
        self._refresh_topbar_icons()
        reference = getattr(self, "reference_chrome", None)
        if reference:
            reference.apply()
        if getattr(self, "acrylic_enabled", False):
            # 亚克力 tint 是塞给 DWM 的一次性值，重绘不会重设它；档位换了要重新塞。
            # 只看"上次申请成功过"这个标志，免得对着本来就没开的窗口白调一次 DWM。
            apply_acrylic(self)
        self.update()
        # 占位符必须**最后**写：上面任何 setStyleSheet（refresh_widgets、reference
        # 的重磨）都会让 Qt 把 QSS 的 color 顺带写进 PlaceholderText，先写会被冲掉。
        self._apply_input_palette()
        self._rendered_theme = chosen
        return chosen

    def _on_system_scheme_changed(self, *_):
        """系统配色变了：只有「跟随系统」档位才跟着动。

        显式选了浅色 / 深色的用户，意图优先于系统——这正是两个档位存在的意义，
        不能因为系统换了深色就把人硬拽过去。档位没变时 `apply_theme` 自己会短路，
        所以这里不必再比一次解析结果。
        """
        self._appearance_controller.system_changed()

    def _sync_appearance(self, *, force=False):
        controller = getattr(self, "_appearance_controller", None)
        if controller is not None:
            controller.refresh(force=force)

    def _on_appearance_changed(self, appearance):
        controller = self._appearance_controller
        self.preferences = merge_appearance(self.preferences, controller.committed)
        self._appearance_preview = controller.preview_preferences
        if getattr(controller, "_forcing", False):
            self._rendered_theme = None
        self.apply_theme(appearance.theme)
        self._apply_appearance(appearance, fields=controller.preview_fields,
                               live=controller.live_preview)
        builder = getattr(self, "_settings_builder", None)
        sync = getattr(builder, "sync_saved_appearance", None)
        if callable(sync):
            sync(controller.committed)
        # 拖动中的中间态不必再核一遍壁纸：它读 QSettings，还会对壁纸文件做一次
        # stat——外观调节期间壁纸不可能被别的窗口换掉，逐帧核纯属白读。
        if not controller.live_preview:
            from .desktop_background_state import apply_saved_background
            apply_saved_background(self)

    def _preview_appearance(self, preferences, changed_fields=None, *, live=False):
        """Keep the settings draft separate from committed preferences.

        `live=True` 是"用户正按着滑动条 / 步进按钮"的中间态。窗口据此走轻量档：
        只做看得见的那部分（面板重绘、气泡、滚动条），把对话区那棵长文本树留到
        松手后的一次完整落账——拖动时设置页正盖在它上面，重排它纯属白烧帧。
        """
        self._appearance_controller.preview(self, preferences, changed_fields, live=live)

    def _apply_appearance(self, preferences, fields=None, *, live=False):
        """把一份外观落到窗口上。

        `fields` 是"本次真正改动的字段"（`None` / 空集 = 全部重来）。以前不管改哪一项
        都走完整路径，于是**拖玻璃不透明度**也会把每条消息的富文本重排一遍——这才是
        滑动卡顿的根。现在只有字体类改动才碰文本，其余各走各的便宜分支。
        """
        # 传进来的多半是 `controller.effective`——一份只由 `APPEARANCE_FIELDS` 拼出来
        # 的"外观快照"。`show_elapsed` / `show_usage` / `show_thinking` 属于"怎么显示"
        # 而非"长什么样"，不在 `APPEARANCE_FIELDS` 里，快照里带的是控制器**构造时**的
        # 旧值（`refresh()` 也从不刷新它们）。消息只在 `ChatMessage.apply_appearance`
        # 里读 `show_elapsed`，不把窗口自己的真实值盖回去，"关掉显示耗时"就永远落不到
        # 任何一条消息上——这正是 `test_ui_audit_fixes` 里那条用例在断的东西。
        preferences = replace(preferences, show_elapsed=self.show_elapsed,
                              show_usage=self.show_usage,
                              show_thinking=self.show_thinking)
        self._appearance_preferences = replace(preferences)
        # 空集与 None 同义：草稿没有任何偏离时无从"按字段裁剪"，保守走完整路径。
        full = not fields or "theme" in fields
        fonts = full or bool(fields & {"chat_font_size", "chat_font_family"})
        # 容器部分（滚动条、边距）永远当场生效；逐条重排消息由 `live` 决定。
        self.transcript.apply_appearance(
            self._appearance_preferences, None if full else fields, live=live)
        # 拖动中的中间态若输入框不可见（设置页嵌在 main_stack 里就是这种情况），
        # 就不必为它重贴一次样式表——setStyleSheet 会触发整棵子树的样式重抛光。
        if fonts and not (live and not self.input.isVisible()):
            font = text_font(preferences.chat_font_size, family=preferences.chat_font_family)
            self.input.setFont(font)
            # 字号和白卡墨色必须同一条 setStyleSheet 路径（见 _apply_input_surface_style）。
            self._apply_input_surface_style(preferences.chat_font_size)
            # 字号变了行高就变了，单行基准高度和最大行数都要重新折算。
            self.input.sync_height()
        self.side.update()
        self.main_panel.update()
        self.file_workspace.update()

    def open_settings(self):
        """Toggle the settings window: pressing 设置 again closes it.

        It is a non-modal window, so the sidebar button stays clickable while it
        is open; the modal variant made the only exits 保存 / 取消.
        """
        if getattr(self, "_settings_dialog", None) is not None:
            self._settings_dialog.close()
            return
        if self.busy:
            self._set_status("请等待当前任务完成。")
            return
        # Opening from a fresh event-loop turn avoids a nested loop on the stack.
        QTimer.singleShot(0, self._open_settings_now)

    def _open_settings_now(self):
        if getattr(self, "_settings_dialog", None) is not None:
            return
        self._sync_appearance()
        settings_project = self.project
        try:
            builder = desktop_panels.SettingsDialog(self)
            dialog = builder.build()
        except Exception as exc:
            self._appearance_controller.finish(self)
            self._set_status(f"打开设置失败：{type(exc).__name__}: {exc}")
            return
        self._settings_dialog = dialog
        self._settings_builder = builder
        embedded = not dialog.isWindow()
        if embedded:
            # 设置页嵌进右侧内容区（main_stack），左侧导航栏**保持可见**：改设置时
            # 仍要看得到会话 / 项目列表，而不是让设置页撑满整个窗口。原先这里会
            # `self.side.hide()`，窗口越宽设置页越像一张独立全屏页。
            # 右侧区域变窄后由 `SettingsPage.resizeEvent` 自动进入紧凑档（收窄导航、
            # 隐去预览栏），窄窗口下也不会挤成一团。
            self.main_stack.addWidget(dialog)
            self.main_stack.setCurrentWidget(dialog)

        def finished(result):
            # Ignore late signals from a settings page that has been replaced.
            if self._settings_dialog is not dialog:
                return
            # 合流的预览定时器可能还挂着一次未落的草稿；先摘掉，免得它在本页
            # 已经关闭之后又把旧草稿推给窗口。
            stop_preview = getattr(builder, "_stop_preview", None)
            if callable(stop_preview):
                stop_preview()
            preferences = builder.result() if (
                result == QDialog.DialogCode.Accepted and self.project == settings_project
            ) else None
            changed = getattr(builder, "result_changed_fields", None)
            fields = changed() if callable(changed) else None
            self._settings_dialog = None
            self._settings_builder = None
            if embedded:
                self.main_stack.setCurrentWidget(self.chat_panel)
                self.main_stack.removeWidget(dialog)
                dialog.deleteLater()
                QTimer.singleShot(0, self, self._layout_stage)
            if preferences is not None:
                # 先落模型配置再应用偏好：偏好里的 provider_index 要按**新的**
                # provider 数量来钳制，顺序反过来会用到过期的列表长度。
                self._persist_provider_changes(builder)
            if preferences is not None and self._apply_settings(preferences, changed_fields=fields):
                background = getattr(builder, "result_background", None)
                background_changed = getattr(builder, "background_changed", lambda: True)
                layout_changed = getattr(builder, "background_layout_changed", lambda: True)
                if callable(background) and background_changed():
                    if self._apply_background_selection(background()):
                        self._apply_background_layout(*builder.result_background_layout())
                elif callable(background) and layout_changed():
                    self._apply_background_layout(*builder.result_background_layout())
            self._appearance_controller.finish(self)

        dialog.finished.connect(finished)
        dialog.show()
        dialog.raise_()
        if dialog.isWindow():
            dialog.activateWindow()

    def _apply_settings(self, preferences, *, changed_fields=None):
        try:
            desktop_panels.save_window_preferences(
                self.project, preferences, settings=self._settings, changed_fields=changed_fields)
        except OSError as exc:
            self._set_status(f"保存设置失败：{exc}")
            return False
        self.preferences = desktop_panels.load_window_preferences(
            self.project, len(self.providers), settings=self._settings, persist=False)
        self._appearance_controller.refresh()
        self._restore_preferences()
        # 保存成功是"预期内的静默结果"，不再往状态栏弹提示；
        # 这里回落到常规内容（用量文本 / 空），顺手把上一条通知和它的定时器清掉。
        self._set_status("")
        return True

    def _permission_changed(self, index):
        if not self.busy:
            self.permission_mode = self.permission_menu.itemData(index)
            self._persist_preferences(permission_mode=self.permission_mode)

    # ── 斜杠命令 ──────────────────────────────────────────────
    def _dispatch_command(self, text: str):
        """Handlers run in a worker thread and answer through the drain queue."""
        prompt_history.append(self.project / ".codepulse", text)
        self.prompt_history = prompt_history.load(self.project / ".codepulse")
        self.input.history = self.prompt_history
        threading.Thread(
            target=run_command,
            args=(text, self.command_registry, self.command_ui),
            daemon=True,
        ).start()

    def _command_output(self, text, is_error=False):
        if not text:
            return
        active = self.transcript.current if self.busy else None
        self.transcript.start_message("assistant", literal=True)
        self.transcript.current.append(text.rstrip() + "\n", "error" if is_error else "command")
        if active is not None and not active.literal:
            self.transcript.current = active
        self.transcript.set_busy(self.busy)
        self._schedule_status_reset()

    def _notice(self, text, error=False):
        if not text:
            return
        if error:
            self._command_output(text, is_error=True)
            return
        reply = self.transcript.current
        if reply is not None and reply.role == 'assistant' and not reply.literal:
            reply.add_activity().add_notice(text)
        else:
            self._set_status(text, timeout_ms=6000)

    def _schedule_status_reset(self):
        if not self.busy:
            self._refresh_usage()

    def _command_completions(self, text):
        if self.busy:
            return []
        return completion_candidates(self.command_registry, text)

    def _apply_permission_mode(self, mode):
        if mode == "plan":
            if not self.plan_mode:
                self._toggle_plan_mode()
            return
        titles = {value: title for title, value, _description, _icon in PERMISSION_CHOICES}
        if mode not in titles:
            return
        if self.plan_mode:
            self._toggle_plan_mode()
        for index in range(self.permission_menu.count()):
            if self.permission_menu.itemData(index) == mode:
                self.permission_menu.setCurrentIndex(index)
                break
        self.permission_mode = mode
        self._set_status(f"权限模式：{titles[mode]}")

    def _resume_from_command(self, arguments):
        return self.conversation_view._resume_from_command(arguments)

    # ── 会话资源：运行时 / 记忆 / Hook / 检查点 ────────────────
    def _reset_session_resources(self):
        """Bind project resources and a fresh runtime to the current session."""
        self.memory_manager = MemoryManager(self.project)
        self.instruction_text = load_instructions(self.project)
        self.hook_engine = load_hooks(self.project)
        self.session_controller.bind(self.project, self.conversation, hook_engine=self.hook_engine)
        # 新会话重新武装 SessionEnd：关闭窗口时它最多派发一次。
        self._session_ended = False
        # SessionStart 还没派发过——它在"本会话第一次提交"时随拦截判定一起跑，
        # 这样注入的 prompt 一定落在第一个请求里，也不给构造窗口就起 worker 线程。
        self._session_hooks_started = False

    def _load_session_hooks(self):
        return load_hooks(self.project)

    def _adopt_session(self, session_id):
        """Point the runtime at an existing session so archives stay together."""
        self.session_controller.bind(self.project, self.conversation, session_id,
                                     active_skills=getattr(self, "active_skills", None), hook_engine=self.hook_engine)
        self.project_registry.visit_session(self.project, session_id)

    # ── Skill：扫描 / 工具 / 斜杠命令 ─────────────────────────
    def _setup_skills(self):
        """Same three-layer scan and tool wiring the terminal client uses."""
        self.active_skills = ActiveSkills()
        self.skills_catalog = load_catalog(self.project)
        registry = new_default_registry(self.project)
        registry.register_skill_tool(LoadSkillTool(self.skills_catalog, self.active_skills, registry))
        registry.register_skill_tool(
            InstallSkillTool(self.skills_catalog, self.project, self._reload_skill_commands)
        )
        for skill in self.skills_catalog.list():
            for spec in skill.tool_specs:
                try:
                    registry.register_skill_tool(SkillTool(spec))
                except ValueError:
                    continue
        for issue in self.skills_catalog.validate_tools(registry):
            self.skills_catalog.remove(issue.skill_name)
        self.skills_registry = registry
        self.skill_tools = [
            registry.get(name) for name in ("load_skill", "install_skill") if registry.get(name) is not None
        ]
        for skill in self.skills_catalog.list():
            self.skill_tools.extend(
                registry.get(spec.name) for spec in skill.tool_specs if registry.get(spec.name) is not None
            )
        self.skill_executor = Executor(
            self.skills_catalog,
            self.active_skills,
            registry,
            self.providers[self.provider_index],
            self._skill_system_prompt,
            permission_engine=PermissionEngine(self.project, sandbox=registry.sandbox),
            permission_prompt=self._ask_permission,
            version=__version__,
        )
        self._reload_skill_commands()

    def _skill_system_prompt(self):
        return self._agent_system_prompt(self.providers[self.provider_index])

    def register_extra_tools(self, registry):
        """Give the turn registry the Skill tools plus the sub-Agent / team tools."""
        for tool in getattr(self, "skill_tools", []):
            try:
                registry.register_skill_tool(tool)
            except ValueError:
                continue
        for tool in (*getattr(self, "agent_tools", []), *getattr(self, "team_tools", [])):
            try:
                registry.register(tool)
            except ValueError:
                continue

    # ── Worktree 隔离（ch14）──────────────────────────────────
    def _setup_worktree(self):
        """目录不是 git 仓库根时保持 None：/worktree 会明确说明原因。"""
        self.active_cwd = ""
        self.worktree_manager = open_manager(self.project)
        if self.worktree_manager is None:
            return
        session = self.worktree_manager.current_session()
        # 上次没退出 Worktree 就关了客户端：恢复成「还在副本里」，否则用户以为
        # 自己的改动落在主仓库上，而实际上它们一直写在副本目录。
        if session is not None and session.worktree_path:
            self.active_cwd = session.worktree_path

    def effective_cwd(self) -> str:
        """本轮的工作目录：进入 Worktree 后是副本路径，否则是项目根。"""
        return self.active_cwd or str(self.project)

    def worktree_accessor(self):
        manager = getattr(self, "worktree_manager", None)
        if manager is None:
            return None
        return WorktreeAdapter(manager, self._set_active_cwd)

    def _set_active_cwd(self, path):
        # 命令分派在线程里跑，这里只改属性；界面上由 /worktree 自己的输出交代
        # 去向，不在这里碰 widget。
        self.active_cwd = str(path or "")

    # ── 子 Agent 与后台任务 ───────────────────────────────────
    def _setup_subagents(self):
        backend = self._project_backends.get(self.project)
        if backend is None:
            backend = ProjectBackend(self.project, getattr(self, "worktree_manager", None))
            self._project_backends[self.project] = backend
        self.project_backend = backend
        self.subagent_catalog = backend.catalog
        self.task_manager = backend.tasks
        self.team_manager = backend.teams
        self.agent_tool = backend.agent_tool
        self.agent_tool.worktree_mgr = getattr(self, "worktree_manager", None)
        self.team_runtime = backend.runtime
        self.agent_tools = backend.agent_tools
        self.team_tools = backend.team_tools
        self._start_task_notifications()
        self._start_team_consumer()

    def team_tool_filter(self, name: str) -> bool:
        """没建团队时把建队/派活类工具藏起来，免得模型对着空气调它们。"""
        from .team import tools as team_tools

        manager = getattr(self, "team_manager", None)
        if manager is None:
            return True
        if name in team_tools.TEAM_ONLY_TOOLS and not manager.list():
            return False
        return True

    def _subagent_host(self):
        """Infrastructure a child Agent shares with the running main Agent."""
        provider = getattr(self, "live_provider", None)
        registry = getattr(self, "live_registry", None)
        if provider is None or registry is None:
            return None
        from .agent.agent_tool import SubAgentHost
        from .llm import new_provider
        cfg = self.providers[min(max(self.provider_index, 0), len(self.providers) - 1)]

        return SubAgentHost(
            provider=provider,
            registry=registry,
            permission_engine=getattr(self, "live_permission", None),
            permission_prompt=self._ask_permission,
            hook_engine=getattr(self, "hook_engine", None),
            version=__version__,
            cwd=self.effective_cwd(),
            system_prompt=self._skill_system_prompt(),
            provider_factory=lambda model: new_provider(cfg.for_model(model)) if model else None,
        )

    def _provider_for_model(self, model):
        """Role definitions may pin a model; other roles inherit the current one."""
        if not model or not self.providers:
            return None
        from .llm import new_provider

        index = min(max(self.provider_index, 0), len(self.providers) - 1)
        return new_provider(self.providers[index].for_model(model))

    def _start_task_notifications(self):
        loop = self.worker_loop()
        manager = self.task_manager
        project = self.project
        sink = self.messages.bind(events.EventScope(project))

        def start():
            previous = getattr(self, "_consumer_task", None)
            if previous is not None and not previous.done():
                previous.cancel()
            self._consumer_task = loop.create_task(self._consume_task_done(manager, project, sink))

        loop.call_soon_threadsafe(start)

    def _start_team_consumer(self):
        """常驻消费队员消息：空闲时唤醒 Lead，与终端版的 drain_leads 同一套语义。"""
        loop = self.worker_loop()
        manager = self.team_manager
        sink = self.messages.bind(events.EventScope(self.project))

        def start():
            previous = getattr(self, "_team_consumer_task", None)
            if previous is not None and not previous.done():
                previous.cancel()
            self._team_consumer_task = loop.create_task(self._consume_team_messages(manager, sink))

        loop.call_soon_threadsafe(start)

    async def _consume_team_messages(self, manager, sink):
        """在 worker 循环线程上收队员消息，只把文本投进队列。

        "要不要开一轮、怎么渲染"全在 GUI 线程的 `_drain` 里决定——这里碰 widget
        就是跨线程操作界面。
        """
        while True:
            await asyncio.sleep(TEAM_POLL_SECONDS)
            try:
                messages = manager.drain_leads()
            except Exception:
                logging.getLogger(__name__).warning("team mailbox drain failed", exc_info=True)
                continue
            if messages:
                sink.put(events.TeamReport("\n".join(messages)))

    async def _shutdown_worker_loop(self):
        """Cancel the notification consumers, then stop the loop itself."""
        for attribute in ("_consumer_task", "_team_consumer_task"):
            task = getattr(self, attribute, None)
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            setattr(self, attribute, None)
        await self._end_session_hooks()
        await asyncio.gather(*(backend.close() for backend in self._project_backends.values()), return_exceptions=True)
        asyncio.get_running_loop().stop()

    # ── Hook 收口 ─────────────────────────────────────────────
    def _hook_payload(self, event: HookEvent, **extra) -> dict:
        runtime = getattr(self, "context_runtime", None)
        payload = {
            "event": event.value,
            "session_id": getattr(self, "session_id", None) or getattr(runtime, "session_id", ""),
            "cwd": str(self.project),
            "mode": getattr(self, "permission_mode", None) or "default",
        }
        payload.update(extra)
        return payload

    def _has_hook_rules(self, event: HookEvent) -> bool:
        """这条事件上有没有规则要跑。

        没有规则就不必惊动 worker 循环——绝大多数使用者根本没配 Hook，不该为
        一个空事件付出一条常驻线程的代价（也让"没装 Hook 时行为与以前完全一致"
        成为可验证的事实，而不是口头保证）。
        """
        engine = getattr(self, "hook_engine", None)
        if engine is None:
            return False
        return any(getattr(rule, "event", None) == event for rule in getattr(engine, "rules", ()))

    def _spawn_hook_chain(self, *steps: tuple[HookEvent, dict]) -> None:
        """按顺序派发一串会话事件，界面不等待 Hook 执行。

        用于 new_chat / 打开历史会话这类**同步**路径：SessionEnd 的 payload 在
        换掉 session_id 之前就抓好了，所以后台任务晚一步跑，看到的仍是旧会话的
        标识。拦截类事件不在这里——它们必须同步返回判定结果（见 _run_prompt_gate）。

        任务记在 worker 循环自己的集合里（不是在 GUI 线程里攒 future），退出时
        由 _drain_hook_chains 在**同一条循环**上等待，避免跨线程等待自己而死锁。
        """
        if not any(self._has_hook_rules(event) for event, _ in steps):
            return
        binding = HookBinding(self.hook_engine, self.context_runtime)
        self.worker_loop().call_soon_threadsafe(self._schedule_hook_chain, steps, binding)

    def _schedule_hook_chain(self, steps: tuple[tuple[HookEvent, dict], ...], binding) -> None:
        """在 worker 循环线程上把一个事件链变成任务。"""
        task = asyncio.ensure_future(binding.chain(steps))
        self._hook_chain_tasks.add(task)
        task.add_done_callback(self._hook_chain_tasks.discard)

    async def _drain_hook_chains(self, timeout: float = 1.5) -> None:
        """给还在飞的会话事件链一个有限的收尾窗口，超时就放弃。

        不加这一步，"刚切完会话就退出"会让 SessionEnd / SessionStart 双双丢失。
        """
        tasks = tuple(self._hook_chain_tasks)
        if not tasks:
            return
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logging.getLogger(__name__).debug("hook chain did not finish before exit")

    async def _dispatch_hook(self, event: HookEvent, **extra) -> DispatchResult:
        """派发一个会话级事件；prompt 动作的文本进入下一轮 reminder 队列。"""
        return await self._dispatch_payload(event, self._hook_payload(event, **extra))

    async def _dispatch_payload(self, event: HookEvent, payload: dict) -> DispatchResult:
        """与 Agent 内部那套一致：Hook 自己的意外只记日志，绝不阻断界面流程。

        唯一的例外是拦截类事件——判定要同步返回给调用方，所以 CancelledError
        继续传播，其余意外由调用方（_run_prompt_gate）按"拦不住"处理。
        """
        return await HookBinding(self.hook_engine, self.context_runtime).dispatch(event, payload)

    async def _end_session_hooks(self, timeout: float = 1.5) -> None:
        """SessionEnd 只派发一次，并给还在跑的异步 Hook 一个收尾窗口。

        桌面端是区别于 TUI 的另一个宿主：没有这一步，退出时还在飞的 async Hook
        会随进程一起消失——用户脚本被杀、通知只发出半截。顺序与 TUI 的
        _close_and_exit 一致：先派发 SessionEnd，再等（有界），最后取消余下的。
        """
        if getattr(self, "_session_ended", False):
            return
        self._session_ended = True
        engine = getattr(self, "hook_engine", None)
        if engine is None:
            return
        # 先给"切换会话"留下的 SessionEnd / SessionStart 链一个窗口，再派发本次
        # 退出的 SessionEnd：否则刚 /clear 或刚打开一个历史会话就关窗，前一条链
        # 会整体消失。这个窗口单独限时，免得把后面 wait_for_pending 的预算挤掉。
        await self._drain_hook_chains(min(timeout, 1.0))
        await self._dispatch_hook(HookEvent.SESSION_END)
        wait = getattr(engine, "wait_for_pending", None)
        if callable(wait):
            try:
                await asyncio.wait_for(wait(), timeout=timeout)
            except asyncio.TimeoutError:
                logging.getLogger(__name__).debug("pending hook actions did not finish before exit")
            except Exception:
                logging.getLogger(__name__).warning("hook drain failed", exc_info=True)
        cancel = getattr(engine, "cancel_pending", None)
        if callable(cancel):
            cancel()

    async def _consume_task_done(self, manager, project, sink):
        """The manager and project stay bound for this consumer's lifetime."""
        queue = manager.subscribe_done()
        while True:
            task_id = await queue.get()
            task = manager.get(task_id)
            if task is None:
                continue
            runtime = getattr(self, "context_runtime", None)
            if runtime is not None and self.project == project:
                runtime.append_reminders([self._task_notification(task)])
            sink.put(events.TaskNotice(str(task.id), str(task.name)))

    @staticmethod
    def _task_notification(task):
        from .task import Status

        if task.status is Status.COMPLETED:
            body = task.result or "（子 Agent 没有返回文本）"
        elif task.err is not None:
            body = f"{type(task.err).__name__}: {task.err}"
        elif task.status is Status.CANCELLED:
            body = "（任务已取消）"
        else:
            body = task.result or "（没有结果）"
        name = f' (name="{task.name}")' if task.name else ""
        return f"<task-notification>\nTask {task.id}{name}: {task.status}\nResult: {body}\n</task-notification>"

    def _skill_summaries(self):
        from .command import SkillSummary

        return [
            SkillSummary(skill.meta.name, skill.meta.description, str(skill.source), skill.meta.mode)
            for skill in self.skills_catalog.list()
        ]

    def _reload_skill_commands(self):
        from .command import register_skills_as_commands, remove_skill_commands

        remove_skill_commands(self.command_registry)
        register_skills_as_commands(self.command_registry, self._skill_summaries(), self.skill_executor)

    def _open_session_by_id(self, session_id):
        return self.conversation_view._open_session_by_id(session_id)

    def _command_extension(self, name, arguments):
        if name == "memory":
            self._memory_command(arguments)
        elif name == "permission":
            requested = arguments.removeprefix("mode ").strip()
            if requested in {"default", "acceptEdits", "plan", "bypassPermissions"}:
                self._apply_permission_mode(requested)
                self._command_output(f"权限模式已切换为 {requested}。")
            elif requested == "reload":
                self._command_output("已重新读取权限规则（每轮请求都会重新加载规则文件）。")
            else:
                self._command_output(
                    "用法：/permission [mode default|acceptEdits|plan|bypassPermissions | reload]", True
                )
        elif name == "resume":
            self._resume_from_command(arguments)
        elif name == "rewind":
            self._rewind_command(arguments)
        elif name == "mcp":
            self._mcp_command(arguments)
        elif name == "settings":
            self.open_settings()
        elif name == "teams":
            # 延后一拍再开模态窗：`_command_extension` 是在 `_drain` 的循环里被调的，
            # 直接在这里 exec() 会把队列的后续处理一起卡在嵌套事件循环里。
            QTimer.singleShot(0, self._show_teams)
        else:
            self._command_output(f"/{name} 在桌面端尚未接入。", True)

    def _memory_command(self, arguments):
        # memory_manager 由 _reset_session_resources() 无条件创建，桌面端长期记忆
        # 是接好的；这里不再留"尚未接入"的分支（那是终端版时代的过时文案）。
        manager = self.memory_manager
        if arguments in {"", "list"}:
            manager.rebuild_index()
            self._command_output(manager.build_system_reminder() or "尚无长期记忆。")
        elif arguments == "rebuild":
            manager.rebuild_index()
            self._command_output("已重建记忆索引。")
        elif arguments.startswith("clear"):
            scope = arguments.partition(" ")[2] or "project"
            if self._confirm("清空长期记忆", f"将删除 {scope} 范围的记忆笔记文件，此操作不可撤销。", "清空"):
                manager.clear(scope)
                self._command_output(f"已清空 {scope} 范围的长期记忆。")
        else:
            self._command_output("用法：/memory [list | rebuild | clear project | clear user | clear all]", True)

    # ── 本轮变更：汇总卡 / 差异 / 撤销 ────────────────────────
    def _project_relative(self, value) -> str:
        path = Path(str(value))
        if not path.is_absolute():
            path = self.project / path
        try:
            return str(path.resolve().relative_to(self.project))
        except (OSError, ValueError):
            return str(path)

    def _backup_text(self, history, backup_name) -> str:
        if not backup_name or history is None:
            return ""
        try:
            return (history.directory / backup_name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _turn_change_rows(self, activity):
        """[(name, added, removed)] measured against this turn's checkpoint."""
        if activity is None:
            return []
        history = getattr(self, "file_history", None)
        snapshots = list(getattr(history, "snapshots", [])) if history is not None else []
        backups = (snapshots[-1].backups or {}) if snapshots else {}
        rows = []
        for path, _added, _removed in activity.edited_files():
            name = self._project_relative(path)
            before = self._backup_text(history, backups.get(name))
            target = Path(str(path))
            if not target.is_absolute():
                target = self.project / target
            after = ""
            if target.is_file():
                try:
                    after = target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    after = ""
            added, removed = _diff_counts(before, after)
            rows.append((name, added, removed))
        return rows

    def _show_turn_changes(self, activity):
        """After a turn: collapse the process and add the change card."""
        rows = self._turn_change_rows(activity)
        row = self.transcript.current
        if not rows or row is None:
            return
        row.add_change_summary(rows)

    def _undo_turn_changes(self):
        snapshots = list(getattr(getattr(self, "file_history", None), "snapshots", []))
        if not snapshots:
            self._set_status("没有可回滚的检查点")
            return
        self._rewind_command(str(len(snapshots) - 1))

    def _show_turn_diff(self, files, *, backups=None, title="本轮代码变更"):
        history = getattr(self, "file_history", None)
        snapshots = list(getattr(history, "snapshots", [])) if history is not None else []
        if backups is None:
            backups = (snapshots[-1].backups or {}) if snapshots else {}
        rows = []
        seen = set()
        for name, _added, _removed in files or []:
            if name in seen:
                continue
            seen.add(name)
            before = self._backup_text(history, backups.get(name))
            target = self.project / name
            after = ""
            if target.is_file():
                try:
                    after = target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    after = ""
            rows.append((name, before, after))
        # 面板模块反过来要导入本模块的 GlassDialog，所以在方法里延迟导入。
        from .desktop_diff import show_turn_diff
        show_turn_diff(self, title, rows)

    def _rewind_command(self, arguments):
        history = getattr(self, "file_history", None)
        snapshots = list(getattr(history, "snapshots", []))
        if not snapshots:
            self._command_output("当前会话没有可回滚的检查点（检查点在每轮用户消息前创建）。")
            return
        if not arguments.strip():
            lines = ["可回滚的检查点（用 /rewind <序号> 恢复代码与对话）："]
            lines.extend(f"  {index}  {snapshot.label}" for index, snapshot in enumerate(snapshots))
            self._command_output("\n".join(lines))
            return
        try:
            index = int(arguments.strip())
        except ValueError:
            self._command_output("用法：/rewind 或 /rewind <序号>", True)
            return
        if not 0 <= index < len(snapshots):
            self._command_output(f"序号需在 0–{len(snapshots) - 1} 之间。", True)
            return
        snapshot = snapshots[index]
        if not self._confirm("回滚检查点", f"恢复到检查点 {index}（{snapshot.label}），并回退对话历史。项目内的代码改动会被撤销。", "回滚"):
            return
        try:
            changes, messages = history.rewind(index, restore_files=True)
        except (OSError, ValueError) as exc:
            self._command_output(f"回滚失败：{exc}", True)
            return
        # Rewind stays in this session: publish the replacement through its
        # writer callback so reopening restores the same rewound history.
        self.conversation.replace_messages(messages)
        self._render_conversation()
        self._set_chat_mode(bool(messages))
        self._command_output(
            f"已回滚到检查点 {index}；恢复的文件：{', '.join(changes) if changes else '无'}"
        )
        if self.session_id is not None:
            try:
                self.session_controller.save()
            except (OSError, ValueError):
                pass

    def _start_compact(self):
        if self.busy:
            self._command_output("请等待当前任务完成。", True)
            return
        if not self.conversation.history:
            self._command_output("当前没有可压缩的对话。")
            return
        self.session_controller.prepare_turn()
        self._cancel_requested.clear()
        provider_cfg = self.providers[self.provider_index]
        self.busy = True
        self._keep_animating()
        self._last_error = ""
        self._stopped = False
        self._set_status("正在压缩上下文…")
        self.send_button.setEnabled(False)
        self.provider_menu.setEnabled(False)
        self.permission_menu.setEnabled(False)
        self.send_controls.setCurrentWidget(self.stop_button)
        self._turn_thread = threading.Thread(target=self._run_compact, args=(provider_cfg,), daemon=True)
        self._turn_thread.start()

    def _mcp_command(self, arguments=""):
        """查看 / 增删 MCP 工具服务；子命令语义与终端版保持一致。

        增删改的是项目级 `.codepulse.yaml`，与终端版同一个文件。桌面端每轮请求都会
        重新连接，所以写入后下一条消息即可生效；这里额外连接一次只是为了当场告诉
        用户"能用/不能用"，验证完就断开，不留下长期存活的客户端。
        """
        parts = [item.strip('"') for item in shlex.split(arguments, posix=False)] if arguments else []
        sub = (parts[0] if parts else "list").lower()
        if sub in {"list", ""}:
            self._mcp_list_command()
        elif sub == "add":
            self._mcp_add_command(parts[1:])
        elif sub == "remove":
            self._mcp_remove_command(parts[1:])
        else:
            self._command_output(MCP_COMMAND_USAGE, True)

    def _mcp_list_command(self):
        rows = configured_mcp_servers(self.project)
        if not rows:
            self._command_output("当前项目未配置 MCP 工具服务。\n\n" + MCP_COMMAND_USAGE)
            return
        state = dict(getattr(self, "mcp_summary", []))
        lines = ["MCP 工具服务："]
        for name, kind, target in rows:
            lines.append(f"  {name}  ·  {kind}  ·  {state.get(name, '本轮未连接')}\n      {target}")
        lines.append(f"配置文件：{Path(self.project) / '.codepulse.yaml'}")
        self._command_output("\n".join(lines))

    @staticmethod
    def _split_mcp_definition(tokens):
        """把 `-e K=V` / `-H K=V` 从命令行里摘出来，返回 (endpoint 与参数, definition)。

        与终端版同一套解析：`-e/--env` 只对 stdio 有意义，`-H/--header` 只对 http
        有意义，所以按 endpoint 类型决定挂到哪一边。
        """
        env: dict[str, str] = {}
        headers: dict[str, str] = {}
        rest: list[str] = []
        pending = None
        for token in tokens:
            if pending == "env" and "=" in token:
                key, value = token.split("=", 1)
                env[key] = value
                pending = None
                continue
            if pending == "header" and "=" in token:
                key, value = token.split("=", 1)
                headers[key] = value
                pending = None
                continue
            if token in {"-e", "--env"}:
                pending = "env"
                continue
            if token in {"-H", "--header"}:
                pending = "header"
                continue
            rest.append(token)
        if not rest:
            return rest, None
        endpoint = rest[0]
        if endpoint.lower().startswith(("http://", "https://")):
            definition = {"type": "http", "url": endpoint}
            if headers:
                definition["headers"] = headers
        else:
            definition = {"type": "stdio", "command": endpoint, "args": rest[1:]}
            if env:
                definition["env"] = env
        return rest, definition

    def _mcp_add_command(self, rest):
        if len(rest) < 2:
            self._command_output(MCP_COMMAND_USAGE, True)
            return
        name = rest[0]
        if name in {row[0] for row in configured_mcp_servers(self.project)}:
            self._command_output(f"{name} 已在配置中；如需更换请先 /mcp remove {name}。", True)
            return
        _tokens, definition = self._split_mcp_definition(rest[1:])
        if definition is None:
            self._command_output(MCP_COMMAND_USAGE, True)
            return
        try:
            upsert_mcp_server(self.project, name, definition)
        except ValueError as exc:
            self._command_output(f"写入配置失败：{exc}", True)
            return
        path = Path(self.project) / ".codepulse.yaml"
        config = next((item for item in load_mcp_servers(self.project) if item.name == name), None)
        if config is None:
            self._command_output(f"配置校验未通过，已写入 {path} 但连接时会被跳过；修正后重试。", True)
            return
        # 用户刚刚亲手写下了启动命令，等于已经确认过来源：直接记住信任，
        # 免得下一条消息又为同一个服务弹一次确认框。
        remember_trust(self.mcp_trust_path, str(self.project.resolve()), name, server_fingerprint(config))
        self._command_output(f"已写入 {path}，正在验证连接 …")
        self._verify_mcp_connection(config)

    def _verify_mcp_connection(self, config):
        """连一次、报结果、立刻断开；真正的注册发生在下一轮请求里。

        必须另起线程：命令分派发生在 GUI 线程上（`_command_extension` 由 `_drain`
        调用），而连接一个 MCP Server 动辄几十秒，在这里同步等待会把整个界面冻住。
        完成后把结果投回队列，由 `_drain` 在 GUI 线程上渲染。
        """

        project = self.project
        sink = self.messages.bind()
        def worker():
            async def probe():
                manager = MCPManager([config], cwd=project)
                try:
                    tools = await manager.connect_one(config)
                    if tools:
                        names = "、".join(tool.name for tool in tools)
                        return True, f"{config.name} 连接成功，提供 {len(tools)} 个工具：{names}"
                    reason = manager.errors.get(config.name) or "没有返回可用工具"
                    return False, f"{config.name} 连接失败：{reason}"
                finally:
                    await manager.close()

            try:
                loop = self.worker_loop()
                future = asyncio.run_coroutine_threadsafe(probe(), loop)
                ok, message = future.result(timeout=MCP_PROBE_TIMEOUT)
            except Exception as exc:  # 超时 / 连接炸了都要给出结论，不能哑火
                ok, message = False, f"{config.name} 验证失败：{type(exc).__name__}: {exc}"
            suffix = "发送下一条消息时会自动加载。" if ok else "配置已保留，修正后重试。"
            sink.put(events.CommandOutput(f"{message}；{suffix}", not ok))

        threading.Thread(target=worker, name="mcp-probe", daemon=True).start()

    def _mcp_remove_command(self, rest):
        if not rest:
            self._command_output(MCP_COMMAND_USAGE, True)
            return
        name = rest[0]
        if remove_mcp_server(self.project, name):
            self._command_output(f"已从 {Path(self.project) / '.codepulse.yaml'} 移除 {name}；下一条消息起不再连接。")
        else:
            self._command_output(f"项目配置里没有 {name}。")

    def _confirm(self, title, detail, accept_text="确认"):
        dialog = GlassDialog(self)
        dialog.setWindowTitle(title)
        dialog.setModal(True)
        dialog.setMinimumWidth(460)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(15)
        layout.addWidget(label(title, font_size=20))
        body = label(detail, "muted")
        body.setWordWrap(True)
        layout.addWidget(body)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(button("取消", dialog.reject))
        row.addWidget(button(accept_text, dialog.accept, "newChat"))
        layout.addLayout(row)
        return dialog.exec() == QDialog.DialogCode.Accepted

    # ── 用量与压缩 ────────────────────────────────────────────
    def _usage_text(self):
        if not (self.total_input_tokens or self.total_output_tokens):
            return ""
        text = f"本次会话用量：输入 {self.total_input_tokens:,} · 输出 {self.total_output_tokens:,}"
        if self.cache_read_tokens or self.cache_write_tokens:
            text += f" · 缓存读 {self.cache_read_tokens:,} / 写 {self.cache_write_tokens:,}"
        return text

    def _refresh_usage(self):
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.refresh()
        if not self.busy:
            self._set_status("")

    def _show_compact(self, compact):
        phase = getattr(compact, "phase", "")
        trigger = "手动" if getattr(compact, "reason", "") == "manual" else "自动"
        if phase == "before":
            self._notice(f"{trigger}压缩上下文：当前约 {compact.before:,} tokens，正在生成摘要…")
        elif phase == "after":
            self._notice(f"{trigger}压缩完成：{compact.before:,} → {compact.after:,} tokens")
        elif phase == "failed":
            self._notice(f"{trigger}压缩失败：{getattr(compact, 'error', '')}", True)

    @staticmethod
    def _text_font(size=16):
        return text_font(size)

    def _start_message(self, role, text="", heading=None, **metadata):
        return self.transcript.start_message(role, text, heading, **metadata)

    def _append(self, text, tag="assistant"):
        self.transcript.append_text(text, tag)

    def _edit_message(self, message):
        index = message.history_index
        if self.busy or message.role != "user" or index is None or not 0 <= index < len(self.conversation.history):
            return
        if self._editing_message is None:
            self._edit_draft = self.input.toPlainText()
            self._edit_attachments = (dict(self._attached_files), dict(self._attached_images))
        self._editing_message = message
        # Historical rows may show a short preview. Edit the original message,
        # rather than the text currently laid out in its widget.
        self.input.setPlainText(self.conversation.history[index].content)
        self._attached_files = {}
        self._attached_images = {f"history:{i}": image for i, image in enumerate(self.conversation.history[index].images)}
        self._refresh_attachments()
        self.edit_notice.show()
        self._layout_stage()
        self.input.setFocus()
        self.input.moveCursor(self.input.textCursor().MoveOperation.End)

    def _cancel_message_edit(self, restore=True):
        if self._editing_message is None:
            return
        self._editing_message = None
        self.edit_notice.hide()
        if restore:
            self.input.setPlainText(self._edit_draft)
            if self._edit_attachments is not None:
                self._attached_files, self._attached_images = self._edit_attachments
                self._refresh_attachments()
        self._edit_draft = ""
        self._edit_attachments = None
        self._layout_stage()

    def send(self):
        prompt = self.input.toPlainText().strip()
        if self._input_locked:
            self._set_status("正在执行 Skill，请稍候…")
            return
        if prompt.startswith("/"):
            self.input.clear()
            self._input_changed()
            self._dispatch_command(prompt)
            return
        if self.busy or (not prompt and not self._attached_files and not self._attached_images):
            return
        draft = self.input.toPlainText()
        if not prompt:
            prompt = "请查看我添加的图片或文件。"
        self.input.clear()
        self._input_changed()
        self._submit(prompt, draft=draft)

    def _submit(self, prompt: str, draft: str = ""):
        """Run one user turn; the caller has already decided the text.

        有会话级 Hook 时先走一段 worker 上的判定（SessionStart + 拦截类
        UserPromptSubmit），判定通过才真正开轮；判定期间 `busy` 为真，界面不会
        被卡住，也不会被重复提交。`draft` 只在被拦下时用来把输入框恢复原样。
        """
        if self.busy or not prompt:
            return
        events = self._prompt_gate_events()
        if events:
            self._hold_prompt_for_gate(prompt, events, draft)
            return
        self._begin_turn(prompt)

    def _prompt_gate_events(self) -> tuple[HookEvent, ...]:
        """开轮之前必须同步拿到判定的事件；没有规则时返回空（完全跳过）。

        `UserPromptSubmit` 是拦截类事件（`hook/event.py` 的 BLOCKING_EVENTS）：
        它的语义就是"在这条输入进入对话之前说不"，所以必须在 add_user 之前跑完，
        而且**每次提交都要跑**。`SessionStart` 同一个会话只补一次——桌面端一个
        进程里可以反复切会话，把"会话开始"锚在**本会话的第一轮提交**上，注入的
        prompt 才能落进第一个请求，也不必因为构造了个窗口就起 worker 线程。
        """
        events: list[HookEvent] = []
        if not self._session_hooks_started and self._has_hook_rules(HookEvent.SESSION_START):
            events.append(HookEvent.SESSION_START)
        if self._has_hook_rules(HookEvent.USER_PROMPT_SUBMIT):
            events.append(HookEvent.USER_PROMPT_SUBMIT)
        return tuple(events)

    def _hold_prompt_for_gate(self, prompt: str, events: tuple[HookEvent, ...], draft: str) -> None:
        """把提交挂起，交 worker 循环判定；结果由 _drain 收回继续。

        判定要跑用户脚本，不能在 GUI 线程上等。这里用 run_coroutine_threadsafe
        把判定排到共享 worker 循环上，回调在线程里把结果放进 messages 队列——
        与整轮请求走的是同一条通道，不需要额外线程。
        """
        self._pending_prompt = (prompt, draft)
        self.busy = True
        self.send_button.setEnabled(False)
        if HookEvent.USER_PROMPT_SUBMIT in events:
            self._set_status("正在检查提示词策略…")
        if HookEvent.SESSION_START in events:
            # 同步置位：判定在跑的时候用户可能再次提交，不能让 SessionStart 发两遍。
            self._session_hooks_started = True
        future = asyncio.run_coroutine_threadsafe(self._run_prompt_gate(prompt, events), self.worker_loop())
        sink = self.messages.bind()
        future.add_done_callback(lambda done: self._prompt_gate_done(done, sink))

    def _prompt_gate_done(self, future, sink=None) -> None:
        """在 worker 循环线程上回调，结果经队列回到 GUI 线程。"""
        try:
            blocked = future.result()
        except Exception:
            logging.getLogger(__name__).warning("prompt gate failed", exc_info=True)
            blocked = None
        (sink or self.messages.bind()).put(events.PromptGateDone(blocked))

    async def _run_prompt_gate(self, prompt: str, events: tuple[HookEvent, ...]):
        """按顺序派发判定事件；被拦下就返回那个 DispatchResult，否则返回 None。"""
        for event in events:
            extra = {"prompt": prompt} if event is HookEvent.USER_PROMPT_SUBMIT else {}
            result = await self._dispatch_hook(event, **extra)
            if event is HookEvent.USER_PROMPT_SUBMIT and result.blocked:
                return result
        return None

    def _finish_prompt_gate(self, blocked) -> None:
        """判定回收：放行则开轮，被拦则退回输入框并如实说明。"""
        pending = self._pending_prompt
        self._pending_prompt = None
        self.busy = False
        self.send_button.setEnabled(True)
        if pending is None:
            return
        prompt, draft = pending
        if blocked is not None:
            self._set_status("")
            if draft:
                # 与 TUI 一致：拦下时不消费输入框内容，用户改完可以直接重发。
                self.input.setPlainText(draft)
                self._input_changed()
            self._notice(blocked.blocked_result(), error=True)
            return
        self._begin_turn(prompt)

    def _begin_turn(self, prompt: str):
        """实际开一轮：写历史、起后台任务。调用方已决定文本。"""
        prompt_history.append(self.project / ".codepulse", prompt)
        self.prompt_history = prompt_history.load(self.project / ".codepulse")
        self.input.history = self.prompt_history
        file_context = json.dumps(
            [{"path": path, "content": content} for path, content in self._attached_files.items()],
            ensure_ascii=False,
        ) if self._attached_files else ""
        self._turn_attachment_context = (
            "用户设定的长期任务目标：\n" + self.goal_text + ("\n\n用户添加的文件：\n" + file_context if file_context else "")
            if self.goal_text else file_context
        )
        if self._editing_message is not None:
            index = self._editing_message.history_index
            original_context = self.conversation.history[index].attachment_context
            if original_context:
                extra = self._turn_attachment_context
                self._turn_attachment_context = original_context + ("\n\n" + extra if extra and extra not in original_context else "")
            self.conversation = Conversation.from_messages(self.conversation.history[:index])
            # Editing forks the conversation into a brand new session.
            self._reset_session_resources()
            self.session_id = None
            self._cancel_message_edit(restore=False)
            self._render_conversation()
        if self.session_id is None:
            # The runtime owns the id so compaction archives and spooled tool
            # results land in the same session directory we save to.
            self.session_id = self.context_runtime.session_id
            self.project_registry.visit_session(self.project, self.session_id)
        if not any(message.role == "user" for message in self.conversation.history):
            self._set_chat_title(prompt)
        self.session_controller.submit_user(prompt, images=list(self._attached_images.values()),
                                            attachment_context=self._turn_attachment_context)
        # Only an accepted user message starts the conversation. Draft edits
        # and a prompt still waiting at a hook gate keep the project row.
        self._set_chat_mode(True)
        sent = self.conversation.history[-1]
        row = self._start_message("user", prompt, created_at=sent.created_at, history_index=len(self.conversation.history)-1)
        row.set_images(sent.images)
        self._attached_files.clear()
        self._attached_images.clear()
        self._refresh_attachments()
        self._start_message("assistant")
        self._launch_turn()

    def _launch_turn(self):
        """Start a worker without re-appending an already submitted user message."""
        self.session_controller.prepare_turn()
        self.busy = True
        self._keep_animating()
        self.transcript.set_busy(True)
        self._cancel_requested.clear()
        self._turn_started = time.monotonic()
        self._turn_stage = "正在连接模型"
        self._turn_outcome = ''
        self._last_error = ""
        self._stopped = False
        self.transcript.start_activity(self._turn_started)
        self.send_button.setEnabled(False)
        self.provider_menu.setEnabled(False)
        self.permission_menu.setEnabled(False)
        self.send_controls.setCurrentWidget(self.stop_button)
        self._set_status("")
        self._turn_thread = threading.Thread(target=self._run_turn, daemon=True)
        self._turn_thread.start()

    # ── 团队窗口与队员消息（ch15）──────────────────────────────
    def _queue_team_message(self, text):
        """队员消息先攒着，等本轮结束再唤醒 Lead。"""
        if not text:
            return
        self._pending_team_messages.append(text)
        self._flush_team_messages()

    def _flush_team_messages(self):
        if self.busy or not self._pending_team_messages:
            return
        text = "\n".join(self._pending_team_messages)
        self._pending_team_messages.clear()
        self._resume_turn_for_team(text)

    def _resume_turn_for_team(self, text):
        """队员的报告直接唤醒 Lead，不用用户再打一行字。

        刻意不走 `_submit`：队员消息不是用户输入，不该进提示词历史、也不该画成
        用户气泡。它作为一条 user 消息进对话（模型必须能看到），界面上只留一行
        提示说明这轮是谁触发的。
        """
        self.session_id = self.session_id or self.context_runtime.session_id
        self._set_chat_mode(True)
        self.conversation.add_user(text)
        self._start_message("assistant")
        self._launch_turn()
        self._turn_stage = "正在整理协作结果"
        activity = self.transcript.activity()
        activity.add_notice("已收到协作成员的结果，正在整理回复。")
        activity.set_phase(self._turn_stage)

    def _show_teams(self):
        """团队列表、成员进度与停止操作；对应终端版的 Ctrl+T。

        刻意用非模态 `show()` 而不是 `exec()`：队员是后台跑着的，团队窗口开着时
        对话还要能继续；`exec()` 会嵌一层事件循环，既挡住后续命令，也让测试没法
        在没有人工关窗的情况下走完。
        """
        existing = getattr(self, "teams_dialog", None)
        if existing is not None:
            existing.raise_()
            existing.activateWindow()
            return
        manager = getattr(self, "team_manager", None)
        if manager is None:
            self._command_output("当前没有团队运行时。", True)
            return
        try:
            dialog = GlassDialog(self)
        except RuntimeError:
            # 延后一拍开窗时窗口本体可能已被销毁（测试收尾常见）：安静放弃。
            return
        self.teams_dialog = dialog
        dialog.finished.connect(lambda _code=0: setattr(self, "teams_dialog", None))
        dialog.setWindowTitle("CodePulse · 团队")
        dialog.setModal(True)
        dialog.setMinimumSize(680, 470)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(label("Agent Teams", font_size=20))
        layout.addWidget(label("队员由模型通过 TeamCreate / SpawnTeammate 建立；这里只做查看与停止。", "muted"))
        listing = QListWidget(dialog)
        detail = ChatPlainTextEdit(dialog)
        detail.setReadOnly(True)
        detail.setFont(text_font(13, mono=True))
        detail.setStyleSheet(
            f"font-family:{typography.font_css(mono=True)};"
            f" font-weight:{typography.font_weight(mono=True)}; font-size:13px;")
        detail.setFixedHeight(170)
        layout.addWidget(listing, 1)
        layout.addWidget(detail)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button("优雅退出", lambda: self._stop_team_member(listing, pairs, False)))
        actions.addWidget(button("终止", lambda: self._stop_team_member(listing, pairs, True)))
        actions.addWidget(button("关闭", dialog.accept, "newChat"))
        layout.addLayout(actions)

        pairs: list = []

        def show_detail():
            index = listing.currentRow()
            if not pairs or index < 0 or index >= len(pairs):
                detail.setPlainText("")
                return
            _team, member = pairs[index]
            detail.setPlainText(
                f"角色：{member.agent_type or 'general-purpose'}\n"
                f"状态：{member.status}（{'运行中' if member.active else '空闲'}）\n"
                f"后端：{member.backend_type}\n"
                f"工作目录：{member.worktree_path or '共享项目目录'}\n"
                f"分支：{member.branch or '-'}\n"
                f"会话：{member.session_id or '-'}\n"
                f"任务：{member.task_id or '-'}\n\n"
                f"{(member.last_message or '（暂无消息）')[:1000]}"
            )

        def refresh():
            current = listing.currentRow()
            pairs.clear()
            for team in manager.list():
                for member in team.members.values():
                    if member.name != "lead":
                        pairs.append((team, member))
            listing.blockSignals(True)
            listing.clear()
            for team, member in pairs:
                activity = f" · {member.last_activity}" if member.last_activity else ""
                listing.addItem(
                    f"{team.name} / {member.name} · {member.status} · {member.tool_count} 次工具 · {member.tokens} tokens{activity}"
                )
            listing.blockSignals(False)
            if pairs:
                listing.setCurrentRow(min(max(current, 0), len(pairs) - 1))
            else:
                listing.addItem("当前没有队员；让 Agent 创建团队并派发任务。")
                listing.setCurrentRow(0)
            show_detail()

        listing.currentRowChanged.connect(lambda _row: show_detail())
        timer = QTimer(dialog)
        timer.timeout.connect(refresh)
        timer.start(int(TEAM_POLL_SECONDS * 1000))
        refresh()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _stop_team_member(self, listing, pairs, force):
        index = listing.currentRow()
        if not pairs or index < 0 or index >= len(pairs):
            return
        team, member = pairs[index]
        manager = self.team_manager
        runtime = getattr(self, "team_runtime", None)

        async def stop():
            if force and runtime is not None:
                await runtime.stop_member(team, member)
            else:
                # 优雅退出走邮箱：让队员自己把当前工作收尾再停。
                await manager.send(team.name, "lead", member.name, "请结束当前工作并退出", type="shutdown_request")

        sink = self.messages.bind()

        def worker():
            try:
                future = asyncio.run_coroutine_threadsafe(stop(), self.worker_loop())
                future.result(timeout=TEAM_STOP_TIMEOUT)
            except Exception as exc:
                sink.put(events.CommandOutput(f"停止队员失败：{type(exc).__name__}: {exc}", True))

        threading.Thread(target=worker, name="team-stop", daemon=True).start()

    def _drain(self):
        return self.conversation_view._drain()

    def _show_permission(self, request, future, loop):
        dialog = GlassDialog(self)
        self.permission_dialog = dialog
        dialog.setWindowTitle("CodePulse · 工具授权")
        dialog.setModal(True)
        dialog.setMinimumWidth(520)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(15)
        connecting = getattr(request, "category", "") == "mcp_server"
        layout.addWidget(label(f"允许{'连接工具服务' if connecting else '执行'} {request.tool_name}？", font_size=20))
        content = ChatPlainTextEdit(request.content or str(request.arguments))
        content.setReadOnly(True)
        if connecting:
            content.setFixedHeight(min(128, max(74, len(content.toPlainText().splitlines())*24)))
        else:
            content.setMaximumHeight(200)
        layout.addWidget(content)
        reason = label(request.reason, "muted")
        reason.setWordWrap(True)
        layout.addWidget(reason)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(button("拒绝", dialog.reject))
        row.addWidget(button("允许并记住" if connecting else "允许本次", dialog.accept, "newChat"))
        layout.addLayout(row)
        def answered(result):
            value = "allow_once" if result == QDialog.DialogCode.Accepted else "deny"
            def resolve():
                if not future.done():
                    future.set_result(value)
            if not loop.is_closed():
                loop.call_soon_threadsafe(resolve)
            self.permission_dialog = None
            self._turn_stage = "正在继续处理"
            dialog.deleteLater()
        dialog.finished.connect(answered)
        dialog.show()

    def stop(self):
        self._cancel_requested.set()
        self._stopped = True
        self._turn_stage = "正在停止"
        if self.loop and self.task and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.task.cancel)
        if self.permission_dialog:
            self.permission_dialog.reject()

    def _end_session_hooks_for_switch(self) -> None:
        """切换 / 清空会话前把 SessionEnd 抓好再异步派发。

        payload 必须在换掉 session_id 之前抓——否则后台任务晚一步跑，看到的已经
        是新会话的标识。真没开始过的会话不派发，免得凭空造一个 SessionEnd。
        """
        if not self._session_hooks_started:
            return
        self._spawn_hook_chain((HookEvent.SESSION_END, self._hook_payload(HookEvent.SESSION_END)))

    def new_chat(self, *, silent=False):
        return self.conversation_view.new_chat(silent=silent)

    def _iter_recent_sessions(self):
        return self.conversation_view._iter_recent_sessions()

    def _refresh_sessions(self):
        return self.conversation_view._refresh_sessions()

    def _session_project(self, item) -> Path:
        return self.conversation_view._session_project(item)

    def _filter_sessions(self, text):
        return self.conversation_view._filter_sessions(text)

    def _show_session_menu(self, position):
        return self.conversation_view._show_session_menu(position)

    def _ask_session_title(self, current):
        return self.conversation_view._ask_session_title(current)

    def _rename_session(self, item):
        return self.conversation_view._rename_session(item)

    def _export_session(self, item):
        return self.conversation_view._export_session(item)

    def _delete_session(self, item):
        return self.conversation_view._delete_session(item)

    def _open_selected_session(self, item):
        return self.conversation_view._open_selected_session(item)

    def _queue_selected_session(self, item):
        return self.conversation_view.queue_selected_session(item)

    def _render_conversation(self):
        return self.conversation_view._render_conversation()

    def _toggle_sidebar(self):
        self.side.setVisible(self.side.isHidden())
        QTimer.singleShot(0, self._layout_stage)

    def _close_settings_page(self):
        settings = getattr(self, "_settings_dialog", None)
        if settings is not None:
            settings.reject()

    def change_project(self):
        if self.busy:
            return
        selected = QFileDialog.getExistingDirectory(self, "选择工作目录", str(self.selected_project or Path.home()))
        if selected:
            self._set_project(Path(selected).resolve(), opened=True)

    def _refresh_projects(self):
        navigation = getattr(self, "sidebar_navigation", None)
        if navigation is not None:
            navigation.refresh(self._iter_recent_sessions())
            return
        while self.projects_layout.count():
            item = self.projects_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.project_buttons = {}
        for project in self.project_paths:
            row = button(project.name or str(project),
                         lambda _checked=False, path=project: self._set_project(path, opened=True),
                         "projectButton")
            row.setProperty("sidebarProject", True)
            row.setProperty("projectActive", project == self.project)
            # 字重由样式表决定，**不要在这里 setWeight/setBold**：样式表在 polish 时
            # 会覆盖程序化设置的字重（实测 `ensurePolished()` 后 `font().weight()`
            # 回到 QSS 的值）。未选中 500 / 选中 700 由
            # `QPushButton#projectButton[projectActive="true"]` 区分。
            # 也别把基础字重写回 600(DemiBold)：在 Noto Sans SC 上会回退到更细的
            # 字面——真实壁纸背景下实测对比度只有 2.31，而 500 是 3.34、700 是 3.48。
            row.setFont(text_font(14))
            row.setFixedHeight(36)
            row.setToolTip(str(project))
            self.projects_layout.addWidget(row)
            self.project_buttons[project] = row
        self.project_label = self.project_buttons.get(self.selected_project)
        self.crumb_project.setText(self.project.name if self.selected_project else "普通聊天")
        self.crumb_project.setToolTip(str(self.selected_project) if self.selected_project else "未选择项目")
        self.projects_scroll.setFixedHeight(min(156, max(36, len(self.project_paths)*40-4)))
        self.project_registry.persist()

    @staticmethod
    def _project_session_key(project):
        return ProjectRegistry.session_key(project)

    def _remember_project_view(self, *, save=False):
        if save:
            self.session_controller.save()
        self.project_registry.remember(self.project, ProjectView(
            self.conversation, self.session_id,
            self.chat_title.toolTip() or self.chat_title.text(), self.input.toPlainText(),
            dict(self._attached_files), dict(self._attached_images), self.session_search.text(),
            (self.total_input_tokens, self.total_output_tokens, self.cache_read_tokens, self.cache_write_tokens),
        ))

    def _restore_project_view(self):
        self._project_restore_done = False
        view = self.project_registry.views.get(self.project)
        if view is not None:
            self.conversation = view.conversation
            if view.session_id:
                self._adopt_session(view.session_id)
            self._render_conversation()
            self._set_chat_mode(bool(self.conversation.history))
            self._set_chat_title(view.title)
            self._attached_files = dict(view.files)
            self._attached_images = dict(view.images)
            self.total_input_tokens, self.total_output_tokens, self.cache_read_tokens, self.cache_write_tokens = view.usage
            self.session_search.setText(view.search)
            self.input.setPlainText(view.draft)
            self._refresh_attachments()
            self._set_status("")
            self._finish_project_restore()
            return
        self._attached_files.clear()
        self._attached_images.clear()
        self.session_search.clear()
        self.total_input_tokens = self.total_output_tokens = 0
        self.cache_read_tokens = self.cache_write_tokens = 0
        self._refresh_attachments()
        session_id = self._settings.value(self._project_session_key(self.project), "")
        if isinstance(session_id, str) and session_id:
            # 走侧栏打开的同一条路径：首屏有界、超大档案交给后台线程读。
            # 项目恢复因此不再取决于它上次会话的上下文有多大。
            accepted = self.conversation_view._request_session_open(
                self.project, session_id, title=None, from_sidebar=False, announce=False,
                on_opened=self._finish_project_restore,
                on_failure=self._forget_restored_session)
            if not accepted:
                self._finish_project_restore()
        else:
            self._finish_project_restore()

    def _finish_project_restore(self):
        """Close out a project restore once its conversation is actually bound.

        The archive may still be loading in the background, so the restore
        callback calls this again when it lands; the local flag keeps the
        refresh and the SessionResume hook to exactly one run per restore.
        """
        if self._project_restore_done:
            return
        self._project_restore_done = True
        self._refresh_sessions()
        if self.session_id:
            self._session_hooks_started = True
            self._spawn_hook_chain((HookEvent.SESSION_RESUME, self._hook_payload(HookEvent.SESSION_RESUME)))

    def _forget_restored_session(self, _error=None):
        """A remembered session that no longer loads must not be retried."""
        self._settings.remove(self._project_session_key(self.project))
        self._finish_project_restore()

    def _set_project(self, project: Path, *, opened: bool, silent: bool = False):
        # `opened` 原本决定要不要在输入框里显示「当前工作文件夹」胶囊。那个胶囊已经删掉
        # （它把系统已知的项目回显进输入框，而输入框的内容是要发给 agent 的），所以这个
        # 参数现在不再影响界面；保留签名是因为调用点很多（侧栏 / 顶部菜单 / 测试）。
        if self.busy:
            return
        project = project.resolve()
        if not project.is_dir():
            self._set_status(f"项目目录不可用：{project}")
            return
        changed = project != self.project
        config = None
        origin = ""
        if changed:
            try:
                project, config, origin = self.project_registry.prepare(
                    project, self.config, self.user_config_path, loader=load)
            except (OSError, ValueError, ConfigError) as exc:
                self._set_status(f"无法切换项目：{exc}")
                return
            try:
                self._cancel_message_edit()
                self._remember_project_view(save=True)
            except OSError as exc:
                # 当前项目的对话落不了盘就不能切——切过去历史就丢了。
                # （PermissionError 也是 OSError，原来的语义就是在这里拦住。）
                self._set_status(f"无法切换项目：{exc}")
                return
            self._close_settings_page()
            self._end_session_hooks_for_switch()
            self._session_hooks_started = False
        self.project = project
        workspace = getattr(self, "file_workspace", None)
        if workspace is not None:
            workspace.sync_context()
        self.project_registry.add(project)
        self._settings.setValue("chat/project_unselected", self.selected_project is None)
        self.goal_text = str(self._settings.value(self._goal_key(project), ""))
        self._refresh_projects()
        self._refresh_attachments()
        if changed:
            self._pending_team_messages.clear()
            self.live_provider = self.live_registry = self.live_permission = None
            # Reload config + preferences before new_chat(), because new_chat()
            # rebuilds the skill executor from self.providers[self.provider_index].
            # 沿用当前配置时这里显式传 self.config（此刻它还是旧项目的），
            # 不能传 None——那会去加载新项目的 config.yaml，又撞回"不存在"。
            self._load_project_context(config if config is not None else self.config)
            self._rebuild_provider_menu()
            self._restore_preferences()
            self.new_chat(silent=silent)
            self._setup_worktree()
            self._setup_subagents()
            if not silent:
                self._restore_project_view()
            if self.selected_project is None:
                self._set_status("")
            elif origin == "global":
                self._set_status(f"{project.name} 没有自己的配置，已沿用全局默认配置")
            elif origin == "current":
                self._set_status(f"{project.name} 还没有自己的配置，沿用当前模型设置")

    def clear_project_selection(self):
        """Leave project chats intact and switch to the separate general workspace."""
        if self.busy or self.selected_project is None:
            return
        try:
            self._general_project.mkdir(parents=True, exist_ok=True)
            if not desktop_panels.preferences_path(self._general_project).exists():
                desktop_panels.save_window_preferences(
                    self._general_project, replace(self.preferences), settings=self._settings, appearance=False)
        except OSError as exc:
            self._set_status(f"无法取消项目选择：{exc}")
            return
        self._set_project(self._general_project, opened=False)

    def closeEvent(self, event):
        if self.busy:
            self.stop()
        thread = getattr(self, "_turn_thread", None)
        is_alive = getattr(thread, "is_alive", None)
        join = getattr(thread, "join", None)
        if callable(is_alive) and is_alive() and callable(join):
            # The worker saves the session in its finally block; wait briefly so
            # closing the window cannot drop the turn that is still running.
            join(timeout=3.0)
        self._remember_project_view()
        if self._remember_geometry and not self._profile_stale():
            self._settings.setValue("geometry", self.saveGeometry())
            self._settings.sync()
        for selector in (self.provider_menu, self.permission_menu):
            if selector.popup is not None:
                selector.popup.close()
        self._drain_timer.stop()
        self._light_timer.stop()
        self._status_timer.stop()
        self.file_workspace.shutdown()
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.hide_popup()
        settings = getattr(self, "_settings_dialog", None)
        if settings is not None:
            settings.close()
        loop = getattr(self, "_worker_loop", None)
        if loop is not None and not loop.is_closed():
            # Stop the shared worker loop so the process can exit cleanly;
            # background tasks only live in memory, like the terminal client.
            # SessionEnd + 异步 Hook 收尾跑在这个协程里，所以等待时间要盖住
            # _end_session_hooks 的收尾窗口（会话事件链 1.0s + wait_for_pending
            # 1.5s），否则脚本会被提前掐断。
            asyncio.run_coroutine_threadsafe(self._shutdown_worker_loop(), loop)
            thread = getattr(self, "_worker_thread", None)
            if thread is not None and thread.is_alive():
                thread.join(timeout=3.5)
        for viewer in list(self._viewers):
            viewer.close()
        self.session_controller.close()
        controller = getattr(self, "_appearance_controller", None)
        if controller is not None:
            controller.detach(self)
            self._appearance_controller = None
        if self._system_scheme_signal is not None:
            try:
                self._system_scheme_signal.disconnect(self._on_system_scheme_changed)
            except (RuntimeError, TypeError):
                pass
        super().closeEvent(event)


def main():
    typography.configure_high_dpi()
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("CodePulse")
    app.setStyle("Fusion")
    # 会话作用域要在启动画面之前定下来：splash 之后的窗口构造会立刻建会话控制器。
    from . import sessions as session_store
    session_store.set_client(session_store.CLIENT_DESKTOP)
    # 用户字体目录（~/.codepulse/fonts/）里的字要先注册再设 app 字体，
    # 否则 FONT_STACK 里的主字体还不存在、这一轮会回退到雅黑。
    load_user_fonts()
    app.setFont(SilverDesktopApp._text_font(14))
    # 单实例守卫必须先于窗口构造：多个窗口并存时，各自关闭都会把内存里的
    # 设置快照写回同一份 desktop.ini，后关的覆盖先关的（界面"被回退"的根因）。
    from .desktop_instance import SingleInstance, activate_existing_window, notify_already_running

    instance = SingleInstance()
    if not instance.acquire():
        activate_existing_window()
        notify_already_running()
        return
    app.aboutToQuit.connect(instance.release)

    # 主窗口构造约 1.3 s，这段时间先前是"点了没反应"。先亮一张与客户端同风格
    # 的启动画面，构建完成再淡出切换。splash 必须在单实例守卫之后——重复启动
    # 时应当直接唤醒已有窗口，而不是先闪一下启动画面。
    #
    # 主题也要在 splash 之前定下来：splash 的 paintEvent 按 typography 的当前
    # 档位取色，而全局默认是浅色。若等 SilverDesktopApp 构造到中途才设置，
    # splash 会先画成白卡、主题切到深色后再重绘一次，用户看到"白 → 深蓝"的
    # 突跳。这里先把已提交的主题读出来应用，第一帧就是正确档位。
    from .desktop_panels import committed_theme
    from .desktop_settings import open_desktop_settings

    try:
        startup_theme = committed_theme(open_desktop_settings())
    except (OSError, RuntimeError):
        startup_theme = None
    if isinstance(startup_theme, str):
        theme.set_theme(startup_theme, app=app)

    from .desktop_splash import SplashScreen

    splash = SplashScreen()
    splash.show()
    splash.bump(0.15)
    app.processEvents()

    try:
        splash.bump(0.35, "正在读取设置…")
        app.processEvents()
        window = SilverDesktopApp(Path(__file__).resolve().parents[2])
    except (ConfigError, OSError) as exc:
        splash.close()
        dialog = GlassDialog()
        dialog.setWindowTitle("CodePulse 配置错误")
        dialog.setMinimumWidth(480)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(16)
        layout.addWidget(label("CodePulse 配置错误", font_size=20))
        detail = label(str(exc), "muted")
        detail.setWordWrap(True)
        layout.addWidget(detail)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(button("关闭", dialog.accept))
        layout.addLayout(row)
        dialog.exec()
        return
    splash.bump(0.75, "正在准备界面…")
    app.processEvents()

    saved_geometry = window._settings.value("geometry")
    if saved_geometry is not None:
        window.restoreGeometry(saved_geometry)
    window._remember_geometry = True
    # 先不 show：交给 splash 淡出动画结束后再露出，避免两窗同屏的突兀切换。
    splash.finish(window)
    from .desktop_appearance_audit import record_appearance_event
    def record_startup():
        appearance = window._appearance_controller.effective
        record_appearance_event(
            window._settings, "desktop-started", source=str(Path(__file__).resolve()),
            entrypoint=sys.argv[0],
            project=str(window.project), saved_theme=appearance.theme,
            rendered_theme=window._rendered_theme, runtime_theme=theme.current(),
            reference_components=window.reference_chrome.active,
            font_size=appearance.chat_font_size, background=window.background_image_path,
            composer_width=window.composer.width(),
            composer_x=window.composer.mapTo(window.stage, QPoint()).x(),
            window_size=[window.width(), window.height()],
        )
    QTimer.singleShot(1200, window, record_startup)
    app.exec()
