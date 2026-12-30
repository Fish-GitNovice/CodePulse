"""Persistent PTY shell with a native, ANSI-aware terminal surface."""
from copy import deepcopy
import ctypes
from pathlib import Path
import os
import re
import shutil
import subprocess
import threading
import time
import weakref

import pyte
from PySide6.QtCore import QEvent, QObject, QRectF, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QKeySequence, QPainter, QPalette, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QSizePolicy, QTextEdit, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_menu import rounded_menu
from codepulse.desktop.theme.desktop_typography import apply_workspace_code_font, draw_text_centred, set_ui_height, ui_px, workspace_mono_font
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollAreaMixin


_CONSOLE_LOCK = threading.Lock()
_ALLOC_CONSOLE_MODE_NEW_WINDOW = 1
_ALLOC_CONSOLE_MODE_NO_WINDOW = 2
_SW_HIDE = 0


def _process_has_console(kernel32) -> bool:
    """Return True if the current process already has a windowed or windowless console."""
    if kernel32.GetConsoleWindow():
        return True
    pids = (ctypes.c_uint32 * 1)()
    return bool(kernel32.GetConsoleProcessList(pids, 1))


def ensure_hidden_console() -> bool:
    """Ensure a Windows GUI (pythonw.exe) process has a hidden/windowless console.

    `pywinpty` calls Win32 `AllocConsole()` + `ShowWindow(hwnd, SW_HIDE)` on the
    first `PtyProcess.spawn()` when the host process has no console attached. That
    briefly flashes a visible `ConsoleWindowClass` window and steals focus on the
    first terminal open after launch.

    Pre-attaching a windowless console via `AllocConsoleWithOptions` (Win11 24H2+)
    prevents any console window from ever being created, while older Windows builds
    fall back to allocating and hiding once before the main window is shown.
    """
    if os.name != 'nt':
        return False
    with _CONSOLE_LOCK:
        try:
            kernel32 = ctypes.windll.kernel32
            if _process_has_console(kernel32):
                return False
            alloc_with_options = getattr(kernel32, 'AllocConsoleWithOptions', None)
            if alloc_with_options is not None:
                from ctypes import wintypes

                class _AllocConsoleOptions(ctypes.Structure):
                    _fields_ = [
                        ('mode', ctypes.c_int),
                        ('useShowWindow', wintypes.BOOL),
                        ('showWindow', wintypes.WORD),
                    ]

                alloc_with_options.argtypes = [
                    ctypes.POINTER(_AllocConsoleOptions),
                    ctypes.POINTER(ctypes.c_int),
                ]
                alloc_with_options.restype = ctypes.c_long
                for mode, use_sw, sw in (
                    (_ALLOC_CONSOLE_MODE_NO_WINDOW, False, 0),
                    (_ALLOC_CONSOLE_MODE_NEW_WINDOW, True, _SW_HIDE),
                ):
                    opts = _AllocConsoleOptions(mode=mode, useShowWindow=use_sw, showWindow=sw)
                    result = ctypes.c_int(0)
                    if alloc_with_options(ctypes.byref(opts), ctypes.byref(result)) >= 0:
                        return True
            if kernel32.AllocConsole():
                from ctypes import wintypes

                kernel32.GetConsoleWindow.argtypes = ()
                kernel32.GetConsoleWindow.restype = wintypes.HWND
                user32 = ctypes.windll.user32
                user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
                user32.ShowWindow.restype = wintypes.BOOL
                hwnd = kernel32.GetConsoleWindow()
                if hwnd:
                    user32.ShowWindow(hwnd, _SW_HIDE)
                return True
        except (AttributeError, OSError):
            return False
    return False


_TERMINAL_SHELL = "auto"
_TERMINAL_SCROLLBACK = 2000
_TERMINAL_FONT_SIZE = 14


def configure_terminal(*, shell: str | None = None, scrollback: int | None = None,
                       font_size: int | None = None) -> None:
    """更新内置终端偏好（新开/重启终端生效，字号可实时重绘）。"""
    global _TERMINAL_SHELL, _TERMINAL_SCROLLBACK, _TERMINAL_FONT_SIZE
    if shell is not None:
        _TERMINAL_SHELL = str(shell)
    if scrollback is not None:
        _TERMINAL_SCROLLBACK = max(200, int(scrollback))
    if font_size is not None:
        _TERMINAL_FONT_SIZE = max(10, min(24, int(font_size)))


def _shell_label(executable: str) -> str:
    name = Path(executable).name.lower()
    if "pwsh" in name:
        return "pwsh"
    if "powershell" in name:
        return "powershell"
    if "bash" in name:
        return "bash"
    return "cmd"


def shell_command(preferred: str | None = None):
    choice = preferred if preferred is not None else _TERMINAL_SHELL
    if os.name == 'nt':
        if choice == 'cmd':
            return [os.environ.get('COMSPEC', 'cmd.exe'), '/d']
        if choice == 'powershell':
            exe = shutil.which('pwsh') or shutil.which('powershell')
            if exe:
                return [exe, '-NoLogo']
        if choice in {'auto', 'git_bash'}:
            git = shutil.which('git')
            if git:
                for relative in ('../bin/bash.exe', '../../bin/bash.exe'):
                    bash = (Path(git).parent / relative).resolve()
                    if bash.is_file():
                        return [str(bash), '--login', '-i']
            if choice == 'git_bash':
                bash = shutil.which('bash')
                if bash:
                    return [bash, '--login', '-i']
        return [os.environ.get('COMSPEC', 'cmd.exe'), '/d']
    if choice in {'git_bash'} and shutil.which('bash'):
        return [shutil.which('bash'), '-i']
    return [os.environ.get('SHELL', '/bin/bash'), '-i']


class TerminalScreen(pyte.HistoryScreen):
    """Keep the primary screen on DEC 1049 and reflow soft-wrapped lines on resize."""

    def __init__(self, columns, lines, write, history=None):
        self._write = write
        self._primary = None
        self._in_draw = False
        self._wrapping_row = None
        super().__init__(columns, lines, history=_TERMINAL_SCROLLBACK if history is None else history)

    def write_process_input(self, data):
        self._write(data)

    def draw(self, data):
        self._in_draw = True
        try:
            super().draw(data)
        finally:
            self._in_draw = False
            self._wrapping_row = None

    def carriage_return(self):
        if getattr(self, '_in_draw', False) and self.cursor.x == self.columns:
            self._wrapping_row = self.buffer[self.cursor.y]
        super().carriage_return()

    def linefeed(self):
        wrapping_row = getattr(self, '_wrapping_row', None)
        self._wrapping_row = None
        if wrapping_row is not None:
            wrapping_row.soft_wrapped = True
        elif self.cursor.y in self.buffer:
            self.buffer[self.cursor.y].soft_wrapped = False
        super().linefeed()

    def erase_in_line(self, how=0, *args, **kwargs):
        if how in (0, 2) and self.cursor.y in self.buffer:
            self.buffer[self.cursor.y].soft_wrapped = False
        super().erase_in_line(how, *args, **kwargs)

    def erase_in_display(self, how=0, *args, **kwargs):
        if how == 0:
            for y in range(self.cursor.y, self.lines):
                if y in self.buffer:
                    self.buffer[y].soft_wrapped = False
        elif how == 1:
            for y in range(self.cursor.y):
                if y in self.buffer:
                    self.buffer[y].soft_wrapped = False
        super().erase_in_display(how, *args, **kwargs)

    def _row_has_content(self, row):
        default_char = self.default_char
        return any(cell != default_char for cell in row.values())

    def resize(self, lines=None, columns=None):
        lines = lines or self.lines
        columns = columns or self.columns
        if lines == self.lines and columns == self.columns:
            return
        if self._primary is not None:
            super().resize(lines=lines, columns=columns)
            return
        while self.history.position < self.history.size:
            self.next_page()
        old_lines, old_columns = self.lines, self.columns
        default_char = self.default_char
        last_used = max(
            self.cursor.y,
            max((y for y in range(old_lines) if y in self.buffer and self._row_has_content(self.buffer[y])), default=-1),
        )
        all_rows = list(self.history.top) + [self.buffer[y] for y in range(last_used + 1)]
        cursor_global_row = len(self.history.top) + self.cursor.y

        logical_lines = []
        current_cells = []
        has_cursor = False
        cursor_offset = 0
        for idx, row in enumerate(all_rows):
            wrapped = bool(getattr(row, 'soft_wrapped', False))
            if wrapped:
                limit = old_columns
            else:
                last_non_default = max(
                    (x for x in range(old_columns) if x in row and row[x] != default_char),
                    default=-1,
                ) + 1
                limit = max(last_non_default, min(self.cursor.x, old_columns)) if idx == cursor_global_row else last_non_default
            if idx == cursor_global_row:
                has_cursor = True
                cursor_offset = len(current_cells) + min(self.cursor.x, old_columns if wrapped else limit)
            current_cells.extend(row[x] for x in range(limit))
            if not wrapped or idx == len(all_rows) - 1:
                logical_lines.append((current_cells, has_cursor, cursor_offset))
                current_cells = []
                has_cursor = False
                cursor_offset = 0

        reflowed = []
        new_cursor_global_row = 0
        new_cursor_x = 0
        for cells, line_has_cursor, line_cursor_offset in logical_lines:
            row = self.buffer.default_factory()
            col = 0
            i = 0
            n = len(cells)
            if n == 0:
                if line_has_cursor:
                    new_cursor_global_row = len(reflowed)
                    new_cursor_x = 0
                reflowed.append(row)
                continue
            while i < n:
                cell = cells[i]
                is_wide = i + 1 < n and cells[i + 1].data == ''
                width = 2 if is_wide else 1
                if col + width > columns and col > 0:
                    row.soft_wrapped = True
                    reflowed.append(row)
                    row = self.buffer.default_factory()
                    col = 0
                if line_has_cursor and i == line_cursor_offset:
                    new_cursor_global_row = len(reflowed)
                    new_cursor_x = col
                row[col] = cell
                if is_wide:
                    row[col + 1] = cells[i + 1]
                col += width
                i += width
            if line_has_cursor and line_cursor_offset >= n:
                new_cursor_global_row = len(reflowed)
                new_cursor_x = col
            row.soft_wrapped = False
            reflowed.append(row)

        total = len(reflowed)
        start = max(0, total - lines)
        if new_cursor_global_row < start:
            start = new_cursor_global_row
        self.history.top.clear()
        self.history.top.extend(reflowed[:start])
        self.history.bottom.clear()
        self.history = self.history._replace(position=self.history.size)
        self.buffer.clear()
        for y, row in enumerate(reflowed[start:start + lines]):
            self.buffer[y] = row
        self.lines = lines
        self.columns = columns
        self.cursor.y = max(0, min(lines - 1, new_cursor_global_row - start))
        self.cursor.x = max(0, min(columns, new_cursor_x))
        self.set_margins()
        self.dirty.update(range(lines))

    def set_mode(self, *modes, **kwargs):
        if kwargs.get('private') and any(mode in (47, 1047, 1049) for mode in modes) and self._primary is None:
            self._primary = deepcopy((self.buffer, self.cursor, self.history))
            self.buffer.clear()
            self.history.top.clear()
            self.history.bottom.clear()
            self.cursor_position()
        super().set_mode(*modes, **kwargs)

    def reset_mode(self, *modes, **kwargs):
        if kwargs.get('private') and any(mode in (47, 1047, 1049) for mode in modes) and self._primary is not None:
            self.buffer, self.cursor, self.history = self._primary
            self._primary = None
            self.dirty.update(range(self.lines))
        super().reset_mode(*modes, **kwargs)


# _flush understands Git Bash drive paths directly. Only MSYS mounts such as
# /usr need a separate process to translate their physical location.
_BASH_PROMPT = r'printf "\033]7;file://localhost%s\007" "$PWD"'
_GIT_BASH_PROMPT = (
    'case "$PWD" in /[a-zA-Z]/*) ' + _BASH_PROMPT +
    r' ;; *) printf "\033]7;file://localhost/%s\007" "$(cygpath -m "$PWD")" ;; esac'
)


class PtyWorker(QObject):
    data = Signal(str)
    ready = Signal(object)
    finished = Signal(str)

    def __init__(self, command, root, size, parent):
        super().__init__(parent)
        self.command, self.root, self.size = command, root, size
        self.process = None
        self.stopped = threading.Event()
        self.cleanup_thread = None
        self.cleanup_done = threading.Event()
        self._kill_lock = threading.Lock()
        self.thread = threading.Thread(target=self.run, name='codepulse-pty', daemon=True)

    def start(self):
        self.thread.start()

    def run(self):
        error = ''
        try:
            from codepulse.child_env import filtered_environment
            env = {**filtered_environment(), 'TERM': 'xterm-256color', 'COLORTERM': 'truecolor',
                   'CHERE_INVOKING': '1', 'PYTHONIOENCODING': 'utf-8'}
            if 'bash' in Path(self.command[0]).name:
                env['PROMPT_COMMAND'] = _GIT_BASH_PROMPT if os.name == 'nt' else _BASH_PROMPT
            if os.name == 'nt':
                ensure_hidden_console()
                from winpty import PtyProcess
                process = PtyProcess.spawn(self.command, cwd=str(self.root), env=env, dimensions=self.size)
            else:
                from ptyprocess import PtyProcessUnicode
                process = PtyProcessUnicode.spawn(self.command, cwd=str(self.root), env=env, dimensions=self.size)
            self.process = process
            if self.stopped.is_set():
                self._kill()
                return
            self._emit_safe(self.ready, process)
            while not self.stopped.is_set():
                data = process.read(16384)
                if data and not self.stopped.is_set():
                    self._emit_safe(self.data, data)
        except EOFError:
            pass
        except Exception as exc:
            error = str(exc)
        finally:
            if not self.stopped.is_set():
                self._emit_safe(self.finished, error)

    def _emit_safe(self, signal, *args):
        if self.stopped.is_set():
            return
        try:
            from shiboken6 import isValid
            if not isValid(self):
                return
            signal.emit(*args)
        except RuntimeError:
            pass

    def _kill(self):
        with self._kill_lock:
            self._kill_process()

    def _kill_process(self):
        # 伪终端 winpty 的 PtyProcess 不是 subprocess.Popen 接口，不走
        # kill_process_tree_sync，而是先 taskkill 清子进程树再调自有 close(force=True)。
        process = self.process
        if process is None:
            return
        try:
            if os.name == 'nt' and process.isalive():
                from codepulse.child_env import runtime_environment
                from codepulse.process_runtime import _taskkill_argv

                subprocess.run(_taskkill_argv(process.pid),
                               capture_output=True, timeout=2,
                               env=runtime_environment(),
                               creationflags=subprocess.CREATE_NO_WINDOW)
            process.close(force=True)
        except (OSError, EOFError, subprocess.SubprocessError):
            pass

    def stop(self):
        self.stopped.set()
        self._kill()
        self.thread.join(timeout=1)
        if self.thread.is_alive():
            # read 可能仍阻塞在 PtyProcess.read：再强制关一次句柄把它唤醒。
            # 仍不退出也只能等句柄释放——线程是 daemon，不会拖住进程退出。
            self._kill()
            self.thread.join(timeout=1)

    def stop_async(self):
        """Detach output immediately; reap the PTY without blocking a tab click."""
        if self.cleanup_thread is not None:
            return
        self.stopped.set()
        for signal in (self.data, self.ready, self.finished):
            try:
                signal.disconnect()
            except (RuntimeError, TypeError):
                pass
        # The terminal can be reset/deleted while cleanup is still using this
        # QObject. Only release it once the reader can no longer emit signals.
        self.setParent(None)

        def cleanup():
            try:
                self.stop()
                if self.thread.ident is not None:
                    self.thread.join(timeout=5.0)
            finally:
                self.cleanup_done.set()
                try:
                    if isValid(self):
                        self.deleteLater()
                except RuntimeError:
                    pass  # QApplication may already have torn down QObjects.

        self.cleanup_thread = threading.Thread(target=cleanup, name='codepulse-pty-close', daemon=True)
        self.cleanup_thread.start()


class TerminalView(RevealScrollAreaMixin, QPlainTextEdit):
    def __init__(self, terminal):
        super().__init__()
        self.terminal = terminal
        self.setObjectName('workspaceTerminalOutput')
        self.setReadOnly(True)
        apply_workspace_code_font(self, _TERMINAL_FONT_SIZE)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFrameShape(QPlainTextEdit.Shape.NoFrame)
        self.document().setDocumentMargin(0)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        self.setAccessibleName('交互终端')
        # 第一帧就必须是透明的：QPlainTextEdit 在样式表生效前会用 palette 的
        # Base 色铺满视口，那一帧是纯白——用户点「打开终端」时看到的"白色闪
        # 一下"就是它。把 Base 直接设成透明，配合不自动填充背景，第一帧就
        # 和面板底色一致。
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Base, QColor(0, 0, 0, 0))
        self.setPalette(palette)
        self.setAutoFillBackground(False)
        self.viewport().setAutoFillBackground(False)

    def keyPressEvent(self, event):
        ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        key = event.key()
        if event.matches(QKeySequence.StandardKey.Copy) and self.textCursor().hasSelection():
            self.copy()
            return
        if (ctrl and shift and key == Qt.Key.Key_V) or event.matches(QKeySequence.StandardKey.Paste):
            self.terminal.paste()
            return
        if ctrl and shift and key == Qt.Key.Key_C:
            self.copy()
            return
        if ctrl and key == Qt.Key.Key_L:
            self.terminal.clear()
            self.terminal.write('\x0c')
            return
        if shift and key in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            return super().keyPressEvent(event)
        sequence = {
            Qt.Key.Key_Return: '\r', Qt.Key.Key_Enter: '\r', Qt.Key.Key_Backspace: '\x7f',
            Qt.Key.Key_Tab: '\t', Qt.Key.Key_Backtab: '\x1b[Z', Qt.Key.Key_Escape: '\x1b',
            Qt.Key.Key_Up: '\x1b[A', Qt.Key.Key_Down: '\x1b[B',
            Qt.Key.Key_Right: '\x1b[C', Qt.Key.Key_Left: '\x1b[D',
            Qt.Key.Key_Home: '\x1b[H', Qt.Key.Key_End: '\x1b[F',
            Qt.Key.Key_Delete: '\x1b[3~', Qt.Key.Key_Insert: '\x1b[2~',
            Qt.Key.Key_PageUp: '\x1b[5~', Qt.Key.Key_PageDown: '\x1b[6~',
            Qt.Key.Key_F1: '\x1bOP', Qt.Key.Key_F2: '\x1bOQ', Qt.Key.Key_F3: '\x1bOR',
            Qt.Key.Key_F4: '\x1bOS', Qt.Key.Key_F5: '\x1b[15~', Qt.Key.Key_F6: '\x1b[17~',
            Qt.Key.Key_F7: '\x1b[18~', Qt.Key.Key_F8: '\x1b[19~', Qt.Key.Key_F9: '\x1b[20~',
            Qt.Key.Key_F10: '\x1b[21~', Qt.Key.Key_F11: '\x1b[23~', Qt.Key.Key_F12: '\x1b[24~',
        }.get(key)
        if ctrl and Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
            sequence = chr(key - Qt.Key.Key_A + 1)
        elif ctrl and key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            sequence = '\x1b[1;5' + ('D' if key == Qt.Key.Key_Left else 'C')
        if sequence is None:
            sequence = event.text()
            if event.modifiers() & Qt.KeyboardModifier.AltModifier:
                sequence = '\x1b' + sequence
        if sequence:
            self.terminal.write(sequence)
        event.accept()

    def inputMethodEvent(self, event):
        if event.commitString():
            self.terminal.write(event.commitString())
        event.accept()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.terminal.schedule_resize()

    def contextMenuEvent(self, event):
        # 和项目菜单、侧栏菜单同一种圆角卡片：原生 QMenu 在深色档下是直角实心块。
        menu = rounded_menu(self)
        copy = menu.addAction('复制', self.copy)
        copy.setEnabled(self.textCursor().hasSelection())
        menu.addAction('粘贴', self.terminal.paste)
        menu.addSeparator()
        menu.addAction('清屏', self.terminal.clear)
        menu.addAction('中断 (Ctrl+C)', lambda: self.terminal.write('\x03'))
        menu.addAction('重启终端', self.terminal.restart)
        menu.exec(event.globalPos())


class _TerminalStatusDot(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(10, 10)
        self._alive = False

    def set_alive(self, alive):
        alive = bool(alive)
        if self._alive != alive:
            self._alive = alive
            self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('live' if self._alive else 'muted'))
            painter.drawEllipse(QRectF(2.0, 2.0, 6.0, 6.0))


class _TerminalActionButton(QPushButton):
    def __init__(self, kind, tip, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.setToolTip(tip)
        self.setAccessibleName(tip)
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        active = self.underMouse() or self.isDown()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if active:
                theme.paint_surface(
                    painter,
                    QRectF(self.rect()),
                    self.width() / 2.0,
                    fill=theme.token_color('selected' if self.isDown() else 'hover'),
                    border=None,
                )
            paint_icon(
                painter,
                self.kind,
                theme.token('ink' if active else 'muted'),
                QRectF(6.0, 6.0, 14.0, 14.0),
            )


class _TerminalHeaderBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('workspaceTerminalBar')
        set_ui_height(self, 38)

    def paintEvent(self, event):
        from codepulse.desktop.theme.desktop_ui import draw_hairline
        with QPainter(self) as painter:
            draw_hairline(painter, 0, self.height() - 1, self.width())


class _TerminalSurfaceFrame(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('workspaceTerminalSurface')

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if theme.animation_enabled():
                fill = theme.token_color('table_bg')
            elif theme.is_dark():
                fill = theme.token_color('canvas')
            else:
                fill = theme.token_color('sheet_alt')
            theme.paint_surface(painter, QRectF(self.rect()), 12, fill=fill, border='border')


class _ShellChip(QLabel):
    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setObjectName('workspaceTerminalShell')
        self.setFont(workspace_mono_font(11))
        self._sync_chip_size()

    def _sync_chip_size(self):
        # Guard unchanged sizes so StyleChange/Polish never emits spurious host LayoutRequests.
        width = max(ui_px(38), self.fontMetrics().horizontalAdvance(self.text()) + ui_px(14))
        height = ui_px(20)
        if self.minimumWidth() != width or self.maximumWidth() != width:
            self.setFixedWidth(width)
        if self.minimumHeight() != height or self.maximumHeight() != height:
            self.setFixedHeight(height)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._sync_chip_size()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            fill = QColor(theme.token_color('hover'))
            theme.paint_surface(painter, QRectF(self.rect()), 6.0, fill=fill, border='border')
            painter.setFont(self.font())
            painter.setPen(theme.token_color('ink_soft'))
            draw_text_centred(painter, QRectF(self.rect()), self.text(), Qt.AlignmentFlag.AlignCenter)


class WorkspaceTerminal(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.setObjectName('workspaceTerminal')
        self.root = self.cwd = Path(owner.host.project).resolve()
        self.process = None
        self.worker = None
        self._retired_workers = []
        self._start_failed = False
        self._pty_size = None
        self._bash = False
        self._pending = []
        self._starting_input: list[str] = []
        self._metadata = ''
        self._rendered_lines = []
        self._rendered_dark = None
        self._rendered_first = 0
        self._history_row_cache = {}
        self._screen_row_cache = {}
        self._last_render_sig = None
        self._last_cursor_row = -1
        self._last_cursor_sig = None
        self.screen = self._create_screen()
        self.stream = pyte.Stream(self.screen)
        layout = QVBoxLayout(self)
        # 左右分别对齐工作台顶栏首个页签底色左缘（6px）与最右收起按钮圆形底色右缘（3px）。
        layout.setContentsMargins(6, 6, 3, 8)
        layout.setSpacing(0)
        self._surface = _TerminalSurfaceFrame(self)
        surface_layout = QVBoxLayout(self._surface)
        surface_layout.setContentsMargins(0, 0, 0, 0)
        surface_layout.setSpacing(0)

        self._header = _TerminalHeaderBar(self._surface)
        header_row = QHBoxLayout(self._header)
        header_row.setContentsMargins(14, 0, 10, 0)
        header_row.setSpacing(8)
        self._status_dot = _TerminalStatusDot(self._header)
        header_row.addWidget(self._status_dot)
        shell_name = _shell_label(shell_command()[0])
        self._shell_badge = _ShellChip(shell_name, self._header)
        header_row.addWidget(self._shell_badge)
        self._cwd_label = QLabel(self._format_cwd(self.cwd), self._header)
        self._cwd_label.setObjectName('workspaceTerminalWhere')
        self._cwd_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._cwd_label.setToolTip(str(self.cwd))
        header_row.addWidget(self._cwd_label, 1)
        self.clear_button = _TerminalActionButton('clear_lines', '清屏 · Ctrl+L', self._header)
        self.clear_button.clicked.connect(self._clear_and_prompt)
        self.interrupt_button = _TerminalActionButton('close', '中断 · Ctrl+C', self._header)
        self.interrupt_button.clicked.connect(lambda: self.write('\x03'))
        self.restart_button = _TerminalActionButton('refresh', '重启终端', self._header)
        self.restart_button.clicked.connect(self.restart)
        for button in (self.clear_button, self.interrupt_button, self.restart_button):
            header_row.addWidget(button)
        surface_layout.addWidget(self._header)

        body_wrap = QWidget(self._surface)
        body_layout = QVBoxLayout(body_wrap)
        body_layout.setContentsMargins(ui_px(14), ui_px(12), ui_px(12), ui_px(12))
        body_layout.setSpacing(0)
        self.output = TerminalView(self)
        body_layout.addWidget(self.output)
        surface_layout.addWidget(body_wrap, 1)
        layout.addWidget(self._surface)

        self.render_timer = QTimer(self)
        self.render_timer.setSingleShot(True)
        self.render_timer.setInterval(30)
        self.render_timer.timeout.connect(self._flush)
        self.resize_timer = QTimer(self)
        self.resize_timer.setSingleShot(True)
        self.resize_timer.setInterval(60)
        self.resize_timer.timeout.connect(self._resize_pty)
        self.start_timer = QTimer(self)
        self.start_timer.setSingleShot(True)
        self.start_timer.timeout.connect(self.start)

    @staticmethod
    def _format_cwd(path: Path) -> str:
        text = str(path)
        home = str(Path.home())
        if text == home:
            return '~'
        if text.startswith(home + os.sep):
            return '~' + text[len(home):].replace('\\', '/')
        return path.name or text

    def _clear_and_prompt(self):
        self.clear()
        self.write('\x0c')
        self.focus_input()

    def _sync_cwd_label(self):
        formatted = self._format_cwd(self.cwd)
        if self._cwd_label.text() != formatted:
            self._cwd_label.setText(formatted)
        self._cwd_label.setToolTip(str(self.cwd))

    def _create_screen(self):
        # Use a weakref write proxy so TerminalScreen never forms a strong
        # reference cycle back to this QWidget (which would defer QWidget
        # teardown into arbitrary cyclic-GC passes).
        terminal_ref = weakref.ref(self)

        def _write_proxy(data):
            terminal = terminal_ref()
            if terminal is not None and isValid(terminal):
                terminal.write(data)

        return TerminalScreen(80, 24, _write_proxy)

    def reset(self, root):
        self.shutdown()
        self._start_failed = False
        self.root = self.cwd = Path(root).resolve()
        self._sync_cwd_label()
        self._status_dot.set_alive(False)
        self._pending.clear()
        self._metadata = ''
        self._rendered_lines = []
        self._rendered_dark = None
        self._rendered_first = 0
        self._history_row_cache = {}
        self._screen_row_cache = {}
        self._last_render_sig = None
        self._last_cursor_row = -1
        self._last_cursor_sig = None
        self.screen = self._create_screen()
        self.stream = pyte.Stream(self.screen)
        self.output.clear()
        self.output.setExtraSelections([])

    def start(self):
        if self.worker is not None or not self.isVisible():
            return
        self._start_failed = False
        # Let the tab/explorer layouts settle before choosing the initial PTY size.
        self.layout().activate()
        self.resize_timer.stop()
        self._resize_pty()
        command = shell_command()
        self._bash = 'bash' in Path(command[0]).name.lower()
        if hasattr(self, '_shell_badge'):
            self._shell_badge.setText(_shell_label(command[0]))
        worker = PtyWorker(command, self.cwd, (self.screen.lines, self.screen.columns), self)
        self.worker = worker
        terminal_ref = weakref.ref(self)

        def _on_data(data):
            term = terminal_ref()
            if term is not None and isValid(term) and worker is term.worker:
                term._receive(data)

        def _on_ready(process):
            term = terminal_ref()
            if term is not None and isValid(term):
                term._ready(worker, process)

        def _on_finished(error):
            term = terminal_ref()
            if term is not None and isValid(term):
                term._finished(worker, error)

        worker.data.connect(_on_data)
        worker.ready.connect(_on_ready)
        worker.finished.connect(_on_finished)
        worker.start()

    def _ready(self, worker, process):
        if worker is self.worker:
            self.process = process
            self._status_dot.set_alive(True)
            self._pty_size = worker.size
            self._resize_pty()
            pending, self._starting_input = self._starting_input, []
            if pending:
                self.write(''.join(pending))

    def _finished(self, worker, error):
        if worker is not self.worker:
            return
        self._flush()
        self._starting_input.clear()
        self.worker = None
        if hasattr(worker, 'cleanup_done') and not worker.cleanup_done.is_set():
            self._retired_workers.append(worker)
        self._retired_workers = [
            item for item in self._retired_workers
            if not hasattr(item, 'cleanup_done') or not item.cleanup_done.is_set()
        ]
        self.process = None
        self._pty_size = None
        self._start_failed = bool(error)
        self._status_dot.set_alive(False)
        self._receive('\r\n' + ('终端启动失败：' + error if error else '[会话已结束，右键可重启终端]'))

    def focus_input(self):
        if self.worker is None and not self._start_failed:
            self.start_timer.start(0)
        self.output.setFocus()

    def showEvent(self, event):
        super().showEvent(event)
        if hasattr(self, 'start_timer') and self.worker is None:
            self._start_failed = False
            self.start_timer.start(0)

    def write(self, text):
        if self.process is None and (self.worker is not None or self.start_timer.isActive()):
            self._starting_input.append(text)
            return
        if self.process is not None:
            try:
                if self._bash:
                    text = text.replace('\r\n', '\n').replace('\r', '\n')
                self.process.write(text)
            except (OSError, EOFError):
                pass

    def paste(self):
        text = QApplication.clipboard().text().replace('\r\n', '\n').replace('\n', '\r')
        if (2004 << 5) in self.screen.mode:
            text = '\x1b[200~' + text + '\x1b[201~'
        self.write(text)

    def _receive(self, data):
        self._pending.append(data)
        if not self.render_timer.isActive():
            self.render_timer.start()

    def _flush(self):
        if not isValid(self) or not isValid(self.output):
            return
        if self._pending:
            data = ''.join(self._pending)
            self._pending.clear()
            self._metadata = (self._metadata + data)[-65536:]
            matches = list(re.finditer(r'\x1b\]7;(.*?)(?:\x07|\x1b\\)', self._metadata))
            if matches:
                path = QUrl(matches[-1][1]).path()
                if os.name == 'nt' and re.match(r'^/[a-zA-Z]/', path):
                    path = path[1] + ':' + path[2:]
                elif os.name == 'nt' and re.match(r'^/[a-zA-Z]:/', path):
                    path = path[1:]
                if path and '\x00' not in path:
                    try:
                        self.cwd = Path(path)
                        self._sync_cwd_label()
                    except (OSError, ValueError):
                        pass
                self._metadata = self._metadata[matches[-1].end():]
            self.stream.feed(data)
        self._render()

    def _render(self):
        if not isValid(self) or not isValid(self.output):
            return
        is_dark = theme.is_dark()
        screen = self.screen
        cursor = screen.cursor
        history_top = list(screen.history.top)
        history_len = len(history_top)
        hist_tail_id = id(history_top[-1]) if history_top else None
        dirty_rows = set(screen.dirty)
        lines = screen.lines
        columns = screen.columns
        render_sig = (
            history_len,
            hist_tail_id,
            cursor.x,
            cursor.y,
            is_dark,
            lines,
            columns,
            self.process is not None,
            cursor.hidden,
        )
        if (not dirty_rows
                and render_sig == getattr(self, '_last_render_sig', None)
                and self._rendered_lines is not None):
            self._paint_cursor(getattr(self, '_rendered_first', 0))
            return

        scroll = self.output.verticalScrollBar()
        at_bottom, value = scroll.value() >= scroll.maximum() - 2, scroll.value()
        old_cursor = self.output.textCursor()
        selection = (old_cursor.anchor(), old_cursor.position()) if old_cursor.hasSelection() else None
        buffer = screen.buffer
        rows = history_top + [buffer[y] for y in range(lines)]
        cursor_row = history_len + cursor.y
        old_cache = getattr(self, '_history_row_cache', {})
        old_screen_cache = getattr(self, '_screen_row_cache', {})
        prev_cursor_row = getattr(self, '_last_cursor_row', -1)
        new_cache = {}
        new_screen_cache = {}
        row_nonempty = []
        for idx, row in enumerate(rows):
            if idx < history_len and id(row) in old_cache and old_cache[id(row)][0] is row:
                cached = old_cache[id(row)]
                new_cache[id(row)] = cached
                row_nonempty.append(cached[1])
            elif idx >= history_len:
                sy = idx - history_len
                cached_screen = old_screen_cache.get(sy)
                if (cached_screen is not None and cached_screen[0] is row
                        and sy not in dirty_rows and idx != cursor_row and idx != prev_cursor_row):
                    new_screen_cache[sy] = cached_screen
                    row_nonempty.append(cached_screen[1])
                else:
                    nonempty = any(c.data.strip() for c in row.values())
                    row_nonempty.append(nonempty)
            else:
                nonempty = any(c.data.strip() for c in row.values())
                row_nonempty.append(nonempty)
        last = max(cursor_row, max((i for i, ne in enumerate(row_nonempty) if ne), default=0))
        # Git Bash 的 PS1 以换行开头，首条提示符会空出最上面一行。跳过开头的
        # 空行（游标行始终保留），让首条提示符贴住上边距，与左侧留白一致。
        first = 0
        while (first < last and first < cursor_row
               and not any(c.data != ' ' or c.bg != 'default' for c in rows[first].values())):
            first += 1
        new_lines = []
        for y in range(first, last + 1):
            row = rows[y]
            if y < history_len and y != cursor_row:
                cached = new_cache.get(id(row))
                if cached is not None and cached[0] is row and cached[2] is not None:
                    new_lines.append(cached[2])
                    continue
            elif y >= history_len and y != cursor_row:
                sy = y - history_len
                cached_screen = new_screen_cache.get(sy)
                if cached_screen is not None and cached_screen[2] is not None:
                    new_lines.append(cached_screen[2])
                    continue
            end = max((x for x, char in row.items() if char.data != ' ' or char.bg != 'default'), default=-1) + 1
            if y == cursor_row:
                end = max(end, cursor.x + 1)
            runs = []
            run, previous = '', None
            for x in range(end):
                char = row[x]
                style = (char.fg, char.bg, char.bold, char.italics, char.underscore, char.reverse)
                if previous is not None and style != previous:
                    runs.append((run, previous))
                    run = ''
                run += char.data
                previous = style
            if run and previous is not None:
                runs.append((run, previous))
            packed = tuple(runs)
            if y < history_len and y != cursor_row:
                new_cache[id(row)] = (row, row_nonempty[y], packed)
            elif y >= history_len and y != cursor_row:
                new_screen_cache[y - history_len] = (row, row_nonempty[y], packed)
            new_lines.append(packed)
        self._history_row_cache = new_cache
        self._screen_row_cache = new_screen_cache
        self._last_cursor_row = cursor_row
        self._rendered_first = first
        self._last_render_sig = render_sig
        self.screen.dirty.clear()

        doc = self.output.document()
        if is_dark == getattr(self, '_rendered_dark', None) and new_lines == getattr(self, '_rendered_lines', None):
            self._paint_cursor(first)
            return

        prev_lines = getattr(self, '_rendered_lines', [])
        common = 0
        dropped = 0
        if is_dark == getattr(self, '_rendered_dark', None) and doc.blockCount() == len(prev_lines):
            limit_common = min(len(prev_lines), len(new_lines))
            while common < limit_common and prev_lines[common] == new_lines[common]:
                common += 1
            # 历史缓冲满 2000 行后顶部每次滑出 k 行：检测平移前缀，只删顶部 k 块，
            # 避免每 30ms 全量清空重写 2000 行。
            if common == 0 and prev_lines and new_lines:
                first_new = new_lines[0]
                max_drop = min(len(prev_lines) - 1, 256)
                for k in range(1, max_drop + 1):
                    if prev_lines[k] == first_new:
                        limit_shift = min(len(prev_lines) - k, len(new_lines))
                        matched = 0
                        while matched < limit_shift and prev_lines[k + matched] == new_lines[matched]:
                            matched += 1
                        if matched >= min(4, limit_shift):
                            dropped = k
                            common = matched
                            break

        formats = {}
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        if dropped > 0:
            drop_block = doc.findBlockByNumber(dropped)
            if drop_block.isValid():
                cursor.setPosition(0)
                cursor.setPosition(drop_block.position(), QTextCursor.MoveMode.KeepAnchor)
                cursor.removeSelectedText()
            else:
                dropped = 0
                common = 0
        if common > 0 and common < len(new_lines):
            block = doc.findBlockByNumber(common)
            if block.isValid():
                cursor.setPosition(block.position())
                cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
                cursor.removeSelectedText()
            else:
                common = 0
                cursor.select(QTextCursor.SelectionType.Document)
                cursor.removeSelectedText()
        elif common > 0 and common == len(new_lines) and (len(prev_lines) - dropped) > len(new_lines):
            block = doc.findBlockByNumber(common)
            if block.isValid():
                cursor.setPosition(max(0, block.position() - 1))
                cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
                cursor.removeSelectedText()
            else:
                common = 0
                cursor.select(QTextCursor.SelectionType.Document)
                cursor.removeSelectedText()
        elif dropped == 0 and common == 0:
            cursor.select(QTextCursor.SelectionType.Document)
            cursor.removeSelectedText()

        total_lines = len(new_lines)
        for idx in range(common, total_lines):
            for run, style in new_lines[idx]:
                if style not in formats:
                    formats[style] = self._format(style)
                cursor.insertText(run, formats[style])
            if idx < total_lines - 1:
                cursor.insertText('\n')
        cursor.endEditBlock()
        self._rendered_lines = new_lines
        self._rendered_dark = is_dark
        if selection:
            limit = doc.characterCount() - 1
            old_cursor.setPosition(min(selection[0], limit))
            old_cursor.setPosition(min(selection[1], limit), QTextCursor.MoveMode.KeepAnchor)
            self.output.setTextCursor(old_cursor)
        if at_bottom:
            scroll.setValue(scroll.maximum())
        else:
            scroll.setValue(value)
        self._paint_cursor(first)

    def _format(self, style):
        fg, bg, bold, italic, underline, reverse = style
        if theme.is_dark():
            palette = {
                'black': '#1f2328', 'red': '#f85149', 'green': '#3fb950', 'brown': '#d29922',
                'blue': '#58a6ff', 'magenta': '#bc8cff', 'cyan': '#39c5cf', 'white': '#d0d7de',
                'brightblack': '#6e7681', 'brightred': '#ff7b72', 'brightgreen': '#56d364',
                'brightbrown': '#e3b341', 'brightblue': '#79c0ff', 'brightmagenta': '#d2a8ff',
                'brightcyan': '#56d4dd', 'brightwhite': '#f0f6fc',
            }
        else:
            palette = {
                'black': '#24292f', 'red': '#cf222e', 'green': '#1a7f37', 'brown': '#9a6700',
                'blue': '#0969da', 'magenta': '#8250df', 'cyan': '#1b7c83', 'white': '#6e7781',
                'brightblack': '#57606a', 'brightred': '#a40e26', 'brightgreen': '#116329',
                'brightbrown': '#7d4e00', 'brightblue': '#218bff', 'brightmagenta': '#a475f9',
                'brightcyan': '#3192aa', 'brightwhite': '#8c959f',
            }

        def color(value, default):
            return theme.token_color(default) if value == 'default' else QColor(palette.get(value, '#' + value))

        foreground = color(fg, 'ink')
        background = QColor(0, 0, 0, 0) if bg == 'default' else QColor(palette.get(bg, '#' + bg))
        if reverse:
            foreground, background = (
                color(bg, 'canvas'),
                theme.token_color('ink') if fg == 'default' else foreground,
            )
        fmt = QTextCharFormat()
        fmt.setForeground(foreground)
        fmt.setBackground(background)
        fmt.setFontWeight(QFont.Weight.Bold if bold else QFont.Weight.Normal)
        fmt.setFontItalic(italic)
        fmt.setFontUnderline(underline)
        return fmt

    def _paint_cursor(self, first=0):
        if not isValid(self) or not isValid(self.output):
            return
        cursor_sig = (
            first,
            self.screen.cursor.y,
            self.screen.cursor.x,
            self.screen.cursor.hidden,
            self.process is not None,
            theme.is_dark(),
            self.output.document().blockCount(),
        )
        if cursor_sig == getattr(self, '_last_cursor_sig', None):
            return
        self._last_cursor_sig = cursor_sig
        selections = []
        if not self.screen.cursor.hidden and self.process is not None:
            row_number = len(self.screen.history.top) + self.screen.cursor.y - first
            block = self.output.document().findBlockByNumber(row_number)
            if block.isValid():
                selection = QTextEdit.ExtraSelection()
                selection.cursor = QTextCursor(block)
                # QTextCursor counts UTF-16 units; terminal columns count display cells.
                row = self.screen.buffer[self.screen.cursor.y]
                prefix = ''.join(row[x].data for x in range(self.screen.cursor.x))
                offset = len(prefix.encode('utf-16-le', 'surrogatepass')) // 2
                selection.cursor.setPosition(min(block.position() + offset, block.position() + block.length() - 1))
                selection.cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
                selection.format.setBackground(theme.token_color('ink_soft'))
                selection.format.setForeground(theme.token_color('canvas'))
                selections.append(selection)
        self.output.setExtraSelections(selections)

    def schedule_resize(self):
        if hasattr(self, 'resize_timer'):
            self.resize_timer.start()
            if self.start_timer.isActive():
                self.start_timer.start(0)

    def _resize_pty(self):
        metrics = self.output.fontMetrics()
        advance = max(1.0, QFontMetricsF(self.output.font()).horizontalAdvance('M'))
        columns = max(20, int(self.output.viewport().width() // advance))
        lines = max(4, self.output.viewport().height() // max(1, metrics.height()))
        size = (lines, columns)
        changed = size != (self.screen.lines, self.screen.columns)
        if changed:
            self.screen.resize(lines=lines, columns=columns)
        # ConPTY/Readline redraw the prompt even on a same-size notification.
        if self.process is not None and size != self._pty_size:
            try:
                self.process.setwinsize(lines, columns)
                self._pty_size = size
            except (OSError, EOFError):
                pass
        if changed:
            self._screen_row_cache.clear()
            self._last_render_sig = None
            self._last_cursor_sig = None
            self._render()

    def clear(self):
        # Consume pending control sequences before erasing the display.
        if self._pending:
            self.render_timer.stop()
            self._flush()
        self.screen.history.top.clear()
        self.screen.history.bottom.clear()
        self.screen.erase_in_display(2)
        self.screen.cursor_position()
        self._screen_row_cache.clear()
        self._last_render_sig = None
        self._last_cursor_sig = None
        self._render()

    def restart(self):
        self.reset(self.cwd)
        self.focus_input()

    def shutdown(self, *, wait=False):
        self._starting_input.clear()
        if self.worker is not None:
            worker, self.worker = self.worker, None
            worker.stop_async()
            self._retired_workers.append(worker)
        self._retired_workers = [worker for worker in self._retired_workers if not worker.cleanup_done.is_set()]
        if wait:
            # Allow normal cleanup at application exit, but a broken PTY must
            # not prevent exit indefinitely. Reapers/readers are daemon threads
            # and retain detached workers until no reader can emit anymore.
            deadline = time.monotonic() + 3
            for worker in self._retired_workers:
                worker.cleanup_thread.join(timeout=max(0, deadline-time.monotonic()))
            self._retired_workers = [worker for worker in self._retired_workers if not worker.cleanup_done.is_set()]
        self.process = None
        self._pty_size = None
        if hasattr(self, 'render_timer'):
            self.render_timer.stop()
            self.resize_timer.stop()
            self.start_timer.stop()
